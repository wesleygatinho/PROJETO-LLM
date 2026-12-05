"""
06_treinar_qlora.py — Etapa 3: especializa um modelo de código por QLoRA com cabeça de classificação.

O que este script faz, em ordem:
  1. Monta o treino a partir do PrimeVul-train: TODAS as funções vulneráveis + as benignas na proporção
     escolhida em --benignas_por_vul ("real" = todas, ~32 por vulnerável; ou um número k).
     Com --parear_tamanho, as k benignas de cada vulnerável são as de tamanho mais parecido (em tokens).
     Motivo: no piloto, o modelo aprendeu "função longa = vulnerável" e passou a dar nota maior à versão
     CORRIGIDA de cada par (o conserto costuma aumentar a função). Com as duas classes do mesmo tamanho,
     esse atalho some do treino. O script imprime a "AUC do tamanho no treino" para conferir (0,5 = sumiu).
     Com --benignas_por_vul par, o treino é o PrimeVul-train PAREADO: cada vulnerável com a SUA versão corrigida
     como benigna. É o treino mais alinhado com o teste pareado: o modelo vê a mesma função antes e depois do
     conserto (verificação de 21/out/2026: o pareado no acaso seria culpa das benignas escolhidas?).
  2. Carrega o modelo BASE (não o Instruct, protocolo §2) em 4 bits NF4, com uma cabeça de 2 saídas.
  3. Congela o modelo e treina só os adaptadores LoRA e a cabeça.
  4. No fim de cada época: salva o adaptador e confere duas coisas na VALIDAÇÃO (o teste não é tocado aqui):
     a AUC numa amostra fixa e, no arquivo pareado da validação, a % de pares em que a função vulnerável
     recebeu nota maior que a sua versão corrigida (empate = meio acerto, para o acaso ser 50%).
     A "melhor época" é escolhida pelo PAREADO.
     Por que não pela AUC: no PrimeVul as funções vulneráveis são bem mais longas (922 tokens contra 297),
     e só o tamanho da função já dá AUC 0,82 no teste. Escolher pela AUC premia esse atalho; o pareado não,
     porque as duas funções do par são quase iguais.
  5. Grava uma linha em ../resultados/treinos_etapa3.csv, a receita completa e a perda passo a passo
     em ../logs/ e, com --repo_hf, envia o adaptador para um repositório PRIVADO do Hugging Face
     (o pod é apagado no fim da sessão; sem isso o adaptador se perde).
  Rede de segurança: a cada --salvar_a_cada_passos passos o adaptador é salvo na pasta "parcial".
  Numa época de 10 horas, é o que sobra se o pod cair (avalie com: 07 ... --epoca parcial).
  Retomada (desde 04/dez/2026, para o Kaggle, cuja sessão morre em 12 h): a pasta "retomada" guarda o estado
  COMPLETO do treino (adaptador, cabeça, otimizador, agenda da lr, posição na época e sementes). Ela é salva a
  cada --retomada_a_cada_min minutos, no fim de cada época e quando --parar_apos_horas manda parar (o script
  sai com código 3). --retomar continua do ponto salvo, com a mesma receita.
  Placas sem bf16 (T4): as contas usam fp16 com escalonamento da perda (GradScaler). Na A40 nada muda (bf16).

Uso (primeira rodada = depuração, poucos minutos):
  python 06_treinar_qlora.py --benignas_por_vul 1 --limite_treino 400 --preco_hora 0.50

Rodada de verdade (exemplo):
  python 06_treinar_qlora.py --benignas_por_vul 1 --parear_tamanho --epocas 3 --seed 1 \
      --preco_hora 0.50 --repo_hf SEU_USUARIO/etapa3-adaptadores
Treino com pares (vulnerável + a sua versão corrigida):
  python 06_treinar_qlora.py --benignas_por_vul par --epocas 3 --seed 1 --preco_hora 0.50

Sessão com tempo contado (Kaggle) e retomada na sessão seguinte:
  python 06_treinar_qlora.py --benignas_por_vul par --epocas 3 --seed 1 --parar_apos_horas 10 --repo_hf U/R
  python 06_treinar_qlora.py --retomar hf:U/R/NOME_DA_RODADA --parar_apos_horas 10 --repo_hf U/R

Depois: python 07_avaliar_classificador.py --rodada ../adapters/NOME_DA_RODADA
"""

import argparse
import bisect
import hashlib
import json
import math
import os
import random
import shutil
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from peft import LoraConfig, TaskType, get_peft_model, prepare_model_for_kbit_training
from tqdm import tqdm

from ambiente import conferir, descrever_ambiente, versao
from classificador import (CAMADAS_LORA, auc_segura, carregar_base, carregar_jsonl, carregar_tokenizer,
                           dividir_por_tokens, fixar_seed, formar_pares, gravar_linha_csv, impressao_digital,
                           metricas_pareadas, montar_lote, nome_calculo, pontuar, qual_release, tipo_calculo,
                           tokenizar)

PASTA_RETOMADA = "retomada"
# Ao retomar, a receita vem da rodada original. Só estes podem mudar, porque não mudam a conta do treino.
OPERACIONAIS = ("preco_hora", "repo_hf", "parar_apos_horas", "retomada_a_cada_min", "salvar_a_cada_passos",
                "tokens_por_passo")
SAIDA_PAROU = 3  # código de saída quando --parar_apos_horas manda parar (o treino continua com --retomar)


def montar_treino(itens, benignas_por_vul, seed, limite):
    """Todas as vulneráveis + benignas na proporção pedida.
    limite > 0 (depuração): N funções no total, metade de cada classe."""
    rng = random.Random(seed)
    vul = [d for d in itens if int(d["target"]) == 1]
    ben = [d for d in itens if int(d["target"]) == 0]
    if limite:
        rng.shuffle(vul)
        rng.shuffle(ben)
        return vul[: limite // 2] + ben[: limite - limite // 2]
    if benignas_por_vul != "real":
        ben = rng.sample(ben, min(len(ben), int(benignas_por_vul) * len(vul)))
    return vul + ben


def benignas_de_mesmo_tamanho(tam_vul, tam_ben, k, seed):
    """Para cada vulnerável, as k benignas de tamanho mais próximo, sem repetir nenhuma.
    Tamanho = nº de tokens que o modelo vê (já cortado em max_tokens). É o que tira do treino o atalho
    "função longa = vulnerável": com as duas classes do mesmo tamanho, o tamanho não serve de pista.
    As vulneráveis são atendidas em ordem sorteada, para nenhuma faixa de tamanho ficar sempre com as sobras.
    Devolve (índices das benignas escolhidas em tam_ben, diferença de tamanho de cada escolha)."""
    rng = random.Random(seed)
    baldes = defaultdict(list)  # tamanho -> benignas ainda disponíveis com esse tamanho
    for j, t in enumerate(tam_ben):
        baldes[t].append(j)
    for balde in baldes.values():
        rng.shuffle(balde)
    tamanhos = sorted(baldes)  # só os tamanhos que ainda têm benigna disponível
    ordem = list(range(len(tam_vul)))
    rng.shuffle(ordem)
    escolhidas, diferencas = [], []
    for i in ordem:
        for _ in range(k):
            if not tamanhos:
                break
            p = bisect.bisect_left(tamanhos, tam_vul[i])
            c = min((c for c in (p - 1, p) if 0 <= c < len(tamanhos)),
                    key=lambda c: (abs(tamanhos[c] - tam_vul[i]), tamanhos[c]))
            t = tamanhos[c]
            escolhidas.append(baldes[t].pop())
            diferencas.append(abs(t - tam_vul[i]))
            if not baldes[t]:
                del baldes[t]
                tamanhos.pop(c)
    return escolhidas, diferencas


def amostra_checagem(itens, limite):
    """Amostra da validação conferida no fim de cada época: todas as vulneráveis + 4 benignas para cada.
    Semente fixa (0): é a mesma amostra em todas as rodadas, então as AUCs são comparáveis.
    A AUC não depende da proporção entre as classes, por isso não precisa da validação inteira."""
    rng = random.Random(0)
    vul = [d for d in itens if int(d["target"]) == 1]
    ben = [d for d in itens if int(d["target"]) == 0]
    if limite:
        vul = rng.sample(vul, min(len(vul), max(1, limite // 2)))
    return vul + rng.sample(ben, min(len(ben), 4 * len(vul)))


def margem_do_acaso(n_pares):
    """Meia-largura do IC95% da % de pares ordenados certo, quando o modelo está no acaso.
    Diferenças menores que isso entre duas épocas são ruído, não melhora."""
    return 100 * 1.96 * 0.5 / math.sqrt(max(1, n_pares))


def lotes_de_treino(seqs, tamanho_lote, seed):
    """Embaralha, junta funções de comprimento parecido no mesmo lote (menos preenchimento = mais rápido)
    e embaralha a ordem dos lotes. Mesma seed + mesma época = mesmos lotes."""
    rng = random.Random(seed)
    indices = list(range(len(seqs)))
    rng.shuffle(indices)
    bloco = tamanho_lote * 50
    lotes = []
    for a in range(0, len(indices), bloco):
        grupo = sorted(indices[a:a + bloco], key=lambda i: len(seqs[i]), reverse=True)
        lotes += [grupo[b:b + tamanho_lote] for b in range(0, len(grupo), tamanho_lote)]
    rng.shuffle(lotes)
    return lotes


def enviar_hf(repo, pasta, nome):
    """Envia a pasta da rodada para um repositório PRIVADO do Hugging Face. Se falhar, o treino segue.
    (Se o repositório já existir como público, continua público: confira no site.)"""
    try:
        from huggingface_hub import HfApi
        api = HfApi()
        api.create_repo(repo, private=True, exist_ok=True)
        api.upload_folder(repo_id=repo, folder_path=str(pasta), path_in_repo=nome,
                          commit_message=f"{nome}: adaptadores")
        print(f"Adaptador enviado. Para avaliar em outro pod: --rodada hf:{repo}/{nome}")
    except Exception as erro:  # rede, token, cota: não vale perder horas de treino por isso
        print("\n" + "!" * 72 + f"\n[ATENÇÃO] Falha ao enviar para o Hugging Face: {erro}\n"
              f"O adaptador está só em {pasta}. Envie à mão antes de apagar o pod.\n" + "!" * 72 + "\n")


def baixar_rodada(rodada):
    """Pasta local da rodada a retomar. 'hf:usuario/repositorio/NOME' baixa do Hugging Face e copia para
    ../adapters/NOME, que é onde o treino continua salvando."""
    if not rodada.startswith("hf:"):
        return Path(rodada)
    usuario, repositorio, nome = rodada[3:].split("/", 2)
    from huggingface_hub import snapshot_download
    raiz = snapshot_download(repo_id=f"{usuario}/{repositorio}", allow_patterns=[f"{nome}/*"])
    destino = Path("../adapters") / nome
    shutil.copytree(Path(raiz) / nome, destino, dirs_exist_ok=True)
    return destino


def assinatura_treino(seqs, alvos):
    """Impressão digital do treino montado (rótulos, tamanhos e começo de cada função). Ao retomar, o treino é
    remontado do zero com a mesma seed; esta conta confere que saiu exatamente o mesmo, na mesma ordem."""
    h = hashlib.sha256(np.asarray(alvos, dtype=np.int64).tobytes())
    for s in seqs:
        h.update(np.int64(len(s)).tobytes())
        h.update(np.asarray(s[:16], dtype=np.int64).tobytes())
    return h.hexdigest()[:16]


def estado_aleatorio():
    return {"python": random.getstate(), "numpy": np.random.get_state(), "torch": torch.get_rng_state(),
            "cuda": torch.cuda.get_rng_state()}


def restaurar_aleatorio(e):
    """Sementes no ponto em que o treino parou (o dropout do LoRA continua a mesma sequência)."""
    random.setstate(e["python"])
    np.random.set_state(e["numpy"])
    torch.set_rng_state(e["torch"])
    torch.cuda.set_rng_state(e["cuda"])


def main():
    ap = argparse.ArgumentParser(description="Etapa 3 — QLoRA + cabeça de classificação (treino).")
    ap.add_argument("--modelo", default="Qwen/Qwen2.5-Coder-3B", help="versão BASE, não Instruct")
    ap.add_argument("--treino", default="../dados/primevul_train.jsonl")
    ap.add_argument("--validacao", default="../dados/primevul_valid.jsonl")
    ap.add_argument("--validacao_pareada", default="../dados/primevul_valid_paired.jsonl",
                    help="pareado da VALIDAÇÃO: é ele que escolhe a melhor época")
    ap.add_argument("--benignas_por_vul", default="",
                    help='"real" (todas as benignas, ~35 por vulnerável), um número k (k benignas por vulnerável) '
                         'ou "par" (a benigna de cada vulnerável é a sua versão corrigida, do --treino_pareado). '
                         'Obrigatório, menos com --retomar')
    ap.add_argument("--treino_pareado", default="../dados/primevul_train_paired.jsonl",
                    help='treino PAREADO, usado só com --benignas_por_vul par')
    ap.add_argument("--parear_tamanho", action="store_true",
                    help="sorteia as benignas com o MESMO tamanho (em tokens) das vulneráveis, para tirar do treino "
                         "o atalho 'função longa = vulnerável'. Exige um número em --benignas_por_vul")
    ap.add_argument("--peso_vul", type=float, default=1.0, help="peso da classe vulnerável na perda (1 = sem peso)")
    ap.add_argument("--epocas", type=int, default=1)
    ap.add_argument("--seed", type=int, default=1, help="rodadas oficiais: 1, 2 e 3 (protocolo §6)")
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--lote", type=int, default=16, help="funções por passo de otimização")
    ap.add_argument("--aquecimento", type=float, default=0.03, help="fração inicial dos passos com lr subindo")
    ap.add_argument("--lora_r", type=int, default=16)
    ap.add_argument("--lora_alpha", type=int, default=32)
    ap.add_argument("--lora_dropout", type=float, default=0.05)
    ap.add_argument("--max_tokens", type=int, default=2048, help="corta funções mais longas (treino e avaliação)")
    ap.add_argument("--tokens_por_passo", type=int, default=16384,
                    help="só memória: o lote é dividido em pedaços com até isso de tokens (a conta não muda)")
    ap.add_argument("--limite_treino", type=int, default=0, help="depuração: só N funções (metade/metade)")
    ap.add_argument("--salvar_a_cada_passos", type=int, default=2000,
                    help="rede de segurança: salva o adaptador em 'parcial' a cada N passos; 0 desliga")
    ap.add_argument("--preco_hora", type=float, default=0.0, help="preço por hora do pod em US$")
    ap.add_argument("--repo_hf", default="", help="usuario/repositorio PRIVADO no Hugging Face para guardar o adaptador")
    ap.add_argument("--observacoes", default="", help="texto livre para a planilha")
    ap.add_argument("--retomar", default="",
                    help="continua uma rodada interrompida: ../adapters/NOME ou hf:usuario/repositorio/NOME. A receita "
                         "vem da rodada; só preço, repositório, tempo e memória podem mudar")
    ap.add_argument("--parar_apos_horas", type=float, default=0.0,
                    help="para sozinho depois de H horas DESTA sessão, salvando o ponto de retomada, e sai com código 3 "
                         "(Kaggle: a sessão morre em 12 h; deixe folga para a checagem do fim da época). 0 = não para")
    ap.add_argument("--retomada_a_cada_min", type=float, default=60.0,
                    help="salva o ponto de retomada a cada N minutos (se a sessão cair, perde-se no máximo isso); "
                         "0 = só no fim das épocas e na parada")
    args = ap.parse_args()
    inicio_sessao = time.time()

    estado = None
    if args.retomar:
        pasta = baixar_rodada(args.retomar)
        arquivo_estado = pasta / PASTA_RETOMADA / "estado.pt"
        if not arquivo_estado.exists():
            raise SystemExit(f"[ERRO] Não achei {arquivo_estado}: essa rodada não tem ponto de retomada.")
        estado = torch.load(arquivo_estado, map_location="cpu", weights_only=False)
        receita = dict(estado["args"])
        receita.update({k: getattr(args, k) for k in OPERACIONAIS})
        receita["retomar"] = args.retomar
        args = argparse.Namespace(**receita)
        nome = estado["nome"]
        print(f"Retomando {nome}: época {estado['epoca']}, {estado['lotes_feitos']} lotes já feitos nela, "
              f"passo {estado['passo']}  (sessão {len(estado['registro'].get('sessoes', [])) + 1})")
    else:
        k_valido = args.benignas_por_vul.isdigit() and int(args.benignas_por_vul) > 0
        if args.benignas_por_vul not in ("real", "par") and not k_valido:
            raise SystemExit('[ERRO] --benignas_por_vul deve ser "real", "par" ou um número inteiro positivo.')
        if args.parear_tamanho and args.benignas_por_vul in ("real", "par"):
            raise SystemExit('[ERRO] --parear_tamanho escolhe k benignas por vulnerável: use um número em --benignas_por_vul.')
        carimbo = datetime.now().strftime("%Y%m%d_%H%M%S")
        marca_lr = "" if args.lr == 2e-4 else f"_lr{args.lr:g}"  # lr fora do padrão entra no nome (ex.: _lr2e-05)
        nome = (f"etapa3_{args.modelo.split('/')[-1]}_ben{args.benignas_por_vul}{'tam' if args.parear_tamanho else ''}"
                f"{marca_lr}_s{args.seed}_{carimbo}" + ("_depuracao" if args.limite_treino > 0 else ""))
        pasta = Path("../adapters") / nome
    fixar_seed(args.seed)  # antes de carregar o modelo: a cabeça nasce aleatória e depende da seed
    depuracao = args.limite_treino > 0
    pasta.mkdir(parents=True, exist_ok=True)
    pasta_logs = Path("../logs")
    pasta_logs.mkdir(parents=True, exist_ok=True)

    # ---- 1) Dados -----------------------------------------------------------
    arquivo_treino = args.treino_pareado if args.benignas_por_vul == "par" else args.treino
    for caminho in (arquivo_treino, args.validacao, args.validacao_pareada):
        if not Path(caminho).exists():
            raise SystemExit(f"[ERRO] Não achei {caminho}. Rode python 00_baixar_primevul.py")
    itens_treino = carregar_jsonl(Path(arquivo_treino))
    release_dados = qual_release(arquivo_treino, len(itens_treino))
    if args.benignas_por_vul == "par":
        # Cada vulnerável com a sua versão corrigida (pares em linhas consecutivas, a mesma regra do teste).
        # Depuração: os primeiros N/2 pares.
        pares_treino, metodo = formar_pares(itens_treino)
        if args.limite_treino:
            pares_treino = pares_treino[: args.limite_treino // 2]
        treino = [itens_treino[i] for par in pares_treino for i in par]
        print(f"Treino com pares: {len(pares_treino)} pares (vulnerável + versão corrigida), formados por {metodo}")
    elif args.parear_tamanho:
        treino = itens_treino  # a escolha das benignas espera a contagem de tokens (passo 2)
    else:
        treino = montar_treino(itens_treino, args.benignas_por_vul, args.seed, args.limite_treino)
    checagem = amostra_checagem(carregar_jsonl(Path(args.validacao)), args.limite_treino)
    # Pareado da validação: os pares vêm em linhas consecutivas, então o limite da depuração pega as primeiras.
    pareado = carregar_jsonl(Path(args.validacao_pareada))
    for pos, d in enumerate(pareado):
        d["_pos"] = pos
    pares_val, _ = formar_pares(pareado)
    checagem_par = pareado[: args.limite_treino] if args.limite_treino else pareado
    dados_sha256 = impressao_digital(Path(arquivo_treino))
    print(f"Checagem por época: {len(checagem)} funções da validação (AUC) + {len(checagem_par)} do pareado da validação")

    # ---- 2) Ambiente, tokens e modelo em 4 bits -----------------------------
    gpu = torch.cuda.get_device_name(0)
    ambiente_confere = conferir(gpu)  # antes de baixar o modelo: dá tempo de parar (Ctrl+C)
    tokenizer = carregar_tokenizer(args.modelo)
    pad_id = tokenizer.pad_token_id
    seqs, cortadas = tokenizar(tokenizer, treino, args.max_tokens)
    alvos = np.array([int(d["target"]) for d in treino], dtype=np.int64)
    pareamento = None
    if args.parear_tamanho:
        idx_vul = [i for i in range(len(alvos)) if alvos[i] == 1]
        idx_ben = [i for i in range(len(alvos)) if alvos[i] == 0]
        if args.limite_treino:  # depuração: poucas vulneráveis, cada uma com as suas benignas de mesmo tamanho
            idx_vul = random.Random(args.seed).sample(idx_vul, min(len(idx_vul), max(1, args.limite_treino // 2)))
        escolhidas, dif = benignas_de_mesmo_tamanho([len(seqs[i]) for i in idx_vul], [len(seqs[j]) for j in idx_ben],
                                                    int(args.benignas_por_vul), args.seed)
        manter = idx_vul + [idx_ben[j] for j in escolhidas]
        seqs, cortadas, alvos = [seqs[i] for i in manter], [cortadas[i] for i in manter], alvos[manter]
        pareamento = {"dif_media_tokens": round(float(np.mean(dif)), 2), "dif_max_tokens": int(max(dif)),
                      "mesmo_tamanho_pct": round(100.0 * float(np.mean(np.array(dif) == 0)), 1)}
        print(f"Benignas de mesmo tamanho: diferença média {pareamento['dif_media_tokens']} tokens "
              f"(máx. {pareamento['dif_max_tokens']}), {pareamento['mesmo_tamanho_pct']}% com o tamanho exato")
    n_vul = int(alvos.sum())
    # Quanto o tamanho sozinho separa as classes NESTE treino: 0,5 = nada (sem atalho); no 1:1 comum dá ~0,8.
    auc_tamanho_treino = auc_segura(alvos, np.array([len(s) for s in seqs], dtype=np.float64))
    print(f"Treino: {len(seqs)} funções ({n_vul} vulneráveis, {len(seqs) - n_vul} benignas)"
          f"{'  [DEPURAÇÃO]' if depuracao else ''}  |  AUC do tamanho no treino: {auc_tamanho_treino:.3f} "
          f"(0,5 = o tamanho não ajuda a separar)")
    seqs_val, _ = tokenizar(tokenizer, checagem, args.max_tokens)
    alvos_val = np.array([int(d["target"]) for d in checagem], dtype=np.int64)
    seqs_par, _ = tokenizar(tokenizer, checagem_par, args.max_tokens)
    tamanho_par = {d["_pos"]: len(s) for d, s in zip(checagem_par, seqs_par)}
    del itens_treino, treino, checagem
    tokens_por_epoca = int(sum(len(s) for s in seqs))
    print(f"Tokens por época: {tokens_por_epoca / 1e6:.1f} milhões  |  funções cortadas em {args.max_tokens}: {sum(cortadas)}")

    print(f"Carregando modelo em 4 bits (NF4): {args.modelo}")
    model = carregar_base(args.modelo, "nf4", pad_id)
    modelo_revisao = (getattr(model.config, "_commit_hash", None) or "")[:12]
    model.config.use_cache = False
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True,
                                            gradient_checkpointing_kwargs={"use_reentrant": False})
    model = get_peft_model(model, LoraConfig(
        task_type=TaskType.SEQ_CLS, r=args.lora_r, lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout,
        target_modules=CAMADAS_LORA, modules_to_save=["score"],
    ))
    treinaveis = [p for p in model.parameters() if p.requires_grad]
    n_treinaveis = sum(p.numel() for p in treinaveis)
    memoria_modelo_gb = torch.cuda.memory_allocated() / 1e9
    print(f"Parâmetros treináveis: {n_treinaveis / 1e6:.1f} M  |  memória do modelo: {memoria_modelo_gb:.1f} GB  |  GPU: {gpu}")

    # ---- 3) Otimizador: lr sobe no aquecimento e desce em linha reta até 0 ----
    passos_por_epoca = math.ceil(len(seqs) / args.lote)
    passos_total = passos_por_epoca * args.epocas
    aquecimento = max(1, round(args.aquecimento * passos_total))
    otimizador = torch.optim.AdamW(treinaveis, lr=args.lr, weight_decay=0.0)
    agenda = torch.optim.lr_scheduler.LambdaLR(otimizador, lambda p: min(
        (p + 1) / aquecimento, max(0.0, (passos_total - p) / max(1, passos_total - aquecimento))))
    pesos = torch.tensor([1.0, args.peso_vul], device="cuda")
    # fp16 (T4) precisa escalonar a perda para os gradientes pequenos não virarem zero; com bf16 (A40) o
    # escalonador fica desligado e cada chamada dele só repassa a conta (o treino é o mesmo de antes).
    calculo = tipo_calculo()
    escalonador = torch.amp.GradScaler("cuda", enabled=calculo == torch.float16)
    assinatura = assinatura_treino(seqs, alvos)
    sessao = {"inicio": datetime.now().strftime("%Y-%m-%d %H:%M"), "gpu": gpu, "calculo": nome_calculo(calculo),
              **descrever_ambiente(), "peft": versao("peft"), "bitsandbytes": versao("bitsandbytes")}
    print(f"Contas em {nome_calculo(calculo)}{' com escalonamento da perda' if escalonador.is_enabled() else ''}")

    registro = {
        "nome": nome, "modelo": args.modelo, "modelo_revisao": modelo_revisao, "args": vars(args),
        "camadas_lora": CAMADAS_LORA, "arquivo_treino": Path(arquivo_treino).name,
        "dados_sha256": dados_sha256, "release_dados": release_dados,
        "depuracao": depuracao,
        "treino": {"n_vul": n_vul, "n_ben": len(seqs) - n_vul, "cortadas": int(sum(cortadas)),
                   "tokens_por_epoca": tokens_por_epoca, "passos_por_epoca": passos_por_epoca,
                   "auc_tamanho": round(auc_tamanho_treino, 4), "pareamento_tamanho": pareamento},
        "checagem_validacao": {"n_vul": int(alvos_val.sum()), "n_ben": int(len(alvos_val) - alvos_val.sum())},
        "checagem_pareada": {"arquivo": Path(args.validacao_pareada).name, "n_funcoes": len(checagem_par)},
        "parametros_treinaveis": n_treinaveis, "ambiente_confere": ambiente_confere,
        "ambiente": {**descrever_ambiente(), "peft": versao("peft"), "bitsandbytes": versao("bitsandbytes"), "gpu": gpu},
        "epocas": [], "melhor_epoca": None, "criterio_melhor_epoca": "pareado da validação (% de pares ordenados, empate = meio acerto)",
        "calculo": nome_calculo(calculo), "assinatura_treino": assinatura, "sessoes": [sessao], "concluido": False,
    }

    # ---- 3b) Retomada: volta exatamente ao ponto salvo ------------------------
    passo, epoca_inicio, lotes_feitos = 0, 1, 0
    tempo_treino, tokens_total, tempo_anterior, passos_nao_finitos = 0.0, 0, 0.0, 0
    arquivo_passos = pasta_logs / f"{nome}_passos.jsonl"
    if estado:
        if estado["assinatura_treino"] != assinatura:
            raise SystemExit("[ERRO] O treino remontado não é o mesmo da rodada original (dados, seed ou tokenizer "
                             "mudaram). Retomar assim misturaria dois treinos.")
        if estado["calculo"] != nome_calculo(calculo):
            raise SystemExit(f"[ERRO] A rodada começou com contas em {estado['calculo']} e esta placa faz "
                             f"{nome_calculo(calculo)}. Misturar os dois numa rodada não vale: retome numa placa do mesmo tipo.")
        por_nome = {n: p for n, p in model.named_parameters() if p.requires_grad}
        if set(por_nome) != set(estado["pesos"]):
            raise SystemExit("[ERRO] Os parâmetros treináveis não batem com os do ponto de retomada.")
        with torch.no_grad():
            for n, p in por_nome.items():
                p.copy_(estado["pesos"][n].to(device=p.device, dtype=p.dtype))
        otimizador.load_state_dict(estado["otimizador"])
        agenda.load_state_dict(estado["agenda"])
        escalonador.load_state_dict(estado["escalonador"])
        restaurar_aleatorio(estado["aleatorio"])
        anterior = estado["registro"]
        mudou = [f"{k}: {anterior['ambiente'].get(k)} -> {v}" for k, v in
                 {**descrever_ambiente(), "peft": versao("peft"), "bitsandbytes": versao("bitsandbytes"), "gpu": gpu}.items()
                 if anterior["ambiente"].get(k) != v]
        if mudou:
            print("[ATENÇÃO] O ambiente desta sessão é diferente do da sessão em que a rodada começou: " + "; ".join(mudou))
        registro = anterior
        registro["sessoes"].append(sessao)
        if registro["ambiente_confere"] != ambiente_confere:
            registro["ambiente_confere"] = "nao"  # sessões em ambientes diferentes: não confere
        ambiente_confere = registro["ambiente_confere"]
        passo, epoca_inicio, lotes_feitos = estado["passo"], estado["epoca"], estado["lotes_feitos"]
        tempo_treino, tokens_total = estado["tempo_treino"], estado["tokens_total"]
        tempo_anterior, passos_nao_finitos = estado["tempo_total"], estado["passos_nao_finitos"]
        if (pasta / PASTA_RETOMADA / "passos.jsonl").exists():
            shutil.copyfile(pasta / PASTA_RETOMADA / "passos.jsonl", arquivo_passos)

    def salvar_retomada(epoca_alvo, feitos, tokens_epoca, soma_perda_epoca, duracao_epoca, flog):
        """Grava o estado completo: dá para continuar dele em outra sessão (até em outro computador).
        epoca_alvo/feitos = de onde continuar (no fim de uma época: a seguinte, com 0 lotes feitos)."""
        pasta_r = pasta / PASTA_RETOMADA
        pasta_r.mkdir(exist_ok=True)
        novo = {
            "versao": 1, "nome": nome, "args": {k: v for k, v in vars(args).items() if k != "retomar"},
            "assinatura_treino": assinatura, "calculo": nome_calculo(calculo),
            "passo": passo, "epoca": epoca_alvo, "lotes_feitos": feitos,
            "tokens_epoca": tokens_epoca, "soma_perda_epoca": soma_perda_epoca, "duracao_epoca": duracao_epoca,
            "tempo_treino": tempo_treino, "tokens_total": tokens_total,
            "tempo_total": tempo_anterior + (time.time() - inicio_sessao), "passos_nao_finitos": passos_nao_finitos,
            "pesos": {n: p.detach().cpu().clone() for n, p in model.named_parameters() if p.requires_grad},
            "otimizador": otimizador.state_dict(), "agenda": agenda.state_dict(),
            "escalonador": escalonador.state_dict(), "aleatorio": estado_aleatorio(), "registro": registro,
        }
        temporario = pasta_r / "estado.pt.tmp"
        torch.save(novo, temporario)
        os.replace(temporario, pasta_r / "estado.pt")  # troca de uma vez: uma queda no meio não estraga o anterior
        flog.flush()
        shutil.copyfile(arquivo_passos, pasta_r / "passos.jsonl")
        (pasta / "rodada.json").write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")

    # ---- 4) Treino ----------------------------------------------------------
    ultimo_salvamento = time.time()
    parou = False
    with arquivo_passos.open("a" if estado else "w", encoding="utf-8") as flog:
        for epoca in range(epoca_inicio, args.epocas + 1):
            model.train()
            lotes = lotes_de_treino(seqs, args.lote, seed=args.seed * 1000 + epoca)
            if estado and epoca == epoca_inicio and lotes_feitos:  # retomada no meio da época
                pular = lotes_feitos
                tokens_epoca, soma_perda_epoca = estado["tokens_epoca"], estado["soma_perda_epoca"]
                t_epoca = time.time() - estado["duracao_epoca"]
            else:
                pular, tokens_epoca, soma_perda_epoca, t_epoca = 0, 0, 0.0, time.time()
            soma_janela, n_janela = 0.0, 0
            barra = tqdm(lotes[pular:], initial=pular, total=len(lotes), desc=f"Época {epoca}/{args.epocas}")
            for k, lote in enumerate(barra, pular + 1):
                ordenado = sorted(lote, key=lambda i: len(seqs[i]), reverse=True)
                perda_lote = 0.0
                for pedaco in dividir_por_tokens(ordenado, seqs, args.tokens_por_passo):
                    ids, mascara = montar_lote(seqs, pedaco, pad_id)
                    y = torch.from_numpy(alvos[pedaco]).cuda()
                    with torch.autocast("cuda", dtype=calculo):
                        logits = model(input_ids=ids, attention_mask=mascara).logits
                    # soma no pedaço / tamanho do lote inteiro = média do lote, qualquer que seja a divisão
                    perda = F.cross_entropy(logits.float(), y, weight=pesos, reduction="sum") / len(lote)
                    escalonador.scale(perda).backward()
                    perda_lote += perda.item()
                    tokens_epoca += int(mascara.sum())
                if not math.isfinite(perda_lote):
                    # Em fp16 o escalonador pula o passo sozinho; aqui só se conta, para a planilha.
                    passos_nao_finitos += 1
                    perda_lote = 0.0
                escalonador.unscale_(otimizador)  # o corte do gradiente vale para o gradiente de verdade
                torch.nn.utils.clip_grad_norm_(treinaveis, 1.0)
                escalonador.step(otimizador)
                escalonador.update()
                agenda.step()
                otimizador.zero_grad(set_to_none=True)
                passo += 1
                if args.salvar_a_cada_passos and passo % args.salvar_a_cada_passos == 0:
                    # Se o pod cair no meio de uma época longa, isto é o que sobra: um modelo treinado
                    # em parte do caminho (o lr ainda não terminou de descer), não uma época completa.
                    model.save_pretrained(str(pasta / "parcial"))
                    registro["parcial"] = {"passo": passo, "epoca": epoca, "de_passos": passos_total,
                                           "hora": datetime.now().strftime("%Y-%m-%d %H:%M")}
                    (pasta / "rodada.json").write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")
                    barra.write(f"  [rede de segurança] adaptador parcial salvo no passo {passo}/{passos_total}")
                    if args.repo_hf:
                        enviar_hf(args.repo_hf, pasta, nome)
                soma_perda_epoca += perda_lote
                soma_janela += perda_lote
                n_janela += 1
                if passo % 20 == 0 or k == len(lotes):  # a cada 20 passos e no último da época
                    tok_s = tokens_epoca / (time.time() - t_epoca)
                    flog.write(json.dumps({"passo": passo, "epoca": epoca, "perda": round(soma_janela / n_janela, 5),
                                           "lr": agenda.get_last_lr()[0], "tokens_por_s": round(tok_s)}) + "\n")
                    flog.flush()
                    barra.set_postfix(perda=f"{soma_janela / n_janela:.4f}", tok_s=f"{tok_s:.0f}")
                    soma_janela, n_janela = 0.0, 0
                if k < len(lotes):  # no último lote não: a época termina logo e salva no fim dela
                    agora = time.time()
                    if args.parar_apos_horas and agora - inicio_sessao > args.parar_apos_horas * 3600:
                        salvar_retomada(epoca, k, tokens_epoca, soma_perda_epoca, agora - t_epoca, flog)
                        barra.close()
                        parou = True
                        break
                    if args.retomada_a_cada_min and agora - ultimo_salvamento > args.retomada_a_cada_min * 60:
                        salvar_retomada(epoca, k, tokens_epoca, soma_perda_epoca, agora - t_epoca, flog)
                        ultimo_salvamento = time.time()
                        barra.write(f"  [retomada] ponto salvo no passo {passo}/{passos_total}")
                        if args.repo_hf:
                            enviar_hf(args.repo_hf, pasta, nome)
            if parou:
                break
            duracao = time.time() - t_epoca
            tempo_treino += duracao
            tokens_total += tokens_epoca

            # ---- fim da época: checagem na validação, salvar, enviar ----
            notas_val = pontuar(model, seqs_val, pad_id, args.tokens_por_passo * 2, desc="Checando validação")
            sinal = np.where(alvos_val == 1, 1.0, -1.0)
            perda_val = float(np.mean(np.logaddexp(0.0, -sinal * notas_val)))  # entropia cruzada
            auc_val = auc_segura(alvos_val, notas_val)
            notas_par = pontuar(model, seqs_par, pad_id, args.tokens_por_passo * 2, desc="Checando pareado")
            r_par = metricas_pareadas({d["_pos"]: float(n) for d, n in zip(checagem_par, notas_par)}, pares_val,
                                      tamanho_por_pos=tamanho_par)
            ordenados_pct = 100.0 * r_par["ordenados"] / max(1, r_par["avaliados"])  # empate = erro (histórico)
            ajust_pct = 100.0 * r_par["ordenados_ajust"] / max(1, r_par["avaliados"])  # empate = meio acerto
            model.save_pretrained(str(pasta / f"epoca_{epoca}"))
            registro["epocas"].append({
                "epoca": epoca, "pareado_ordenados_pct": round(ordenados_pct, 2),
                "pareado_ordenados_ajust_pct": round(ajust_pct, 2),
                "pareado_P_C_pct": round(100.0 * r_par["P_C"] / max(1, r_par["avaliados"]), 2),
                "pareado_pares": r_par["avaliados"],
                "pareado_corr_tamanho": round(r_par["corr_tamanho"], 3), "pareado_empatados": r_par["empatados"],
                "auc_validacao": round(auc_val, 4), "perda_validacao": round(perda_val, 5),
                "perda_treino": round(soma_perda_epoca / passos_por_epoca, 5), "tempo_s": round(duracao, 1),
                "tokens_por_s": round(tokens_epoca / duracao),
            })
            # Critério: pareado da validação com empate = meio acerto (desde 06/out/2026; antes, empate = erro —
            # em todas as rodadas com empates registrados a melhor época sai a mesma). Igualdade entre épocas desempata pela AUC.
            registro["melhor_epoca"] = max(
                registro["epocas"],
                key=lambda e: (e["pareado_ordenados_ajust_pct"],
                               -1.0 if math.isnan(e["auc_validacao"]) else e["auc_validacao"]))["epoca"]
            (pasta / "rodada.json").write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"Época {epoca}: perda treino={soma_perda_epoca / passos_por_epoca:.4f}  |  "
                  f"pareado da validação: {ajust_pct:.1f}% ordenados (empate = meio acerto; acaso 50% ± {margem_do_acaso(r_par['avaliados']):.1f}), "
                  f"P-C={100.0 * r_par['P_C'] / max(1, r_par['avaliados']):.1f}%, "
                  f"nota × tamanho nos pares={r_par['corr_tamanho']:+.2f} (só tamanho = +1), empatados={r_par['empatados']}  |  "
                  f"AUC={auc_val:.4f} perda={perda_val:.4f}  |  {duracao / 60:.1f} min, {tokens_epoca / duracao:.0f} tokens/s")
            salvar_retomada(epoca + 1, 0, 0, 0.0, 0.0, flog)  # a próxima época começa do zero
            ultimo_salvamento = time.time()
            if args.repo_hf:
                enviar_hf(args.repo_hf, pasta, nome)
            if (epoca < args.epocas and args.parar_apos_horas
                    and time.time() - inicio_sessao > args.parar_apos_horas * 3600):
                parou = True
                break

    if parou:
        if args.repo_hf:
            enviar_hf(args.repo_hf, pasta, nome)
        origem = f"hf:{args.repo_hf}/{nome}" if args.repo_hf else str(pasta)
        print("\n================ TREINO PAUSADO ================")
        print(f"Passaram {args.parar_apos_horas} h nesta sessão: o ponto de retomada foi salvo no passo {passo}/{passos_total}.")
        print(f"Para continuar: python 06_treinar_qlora.py --retomar {origem} --parar_apos_horas {args.parar_apos_horas}"
              + (f" --repo_hf {args.repo_hf}" if args.repo_hf else "") + f" --preco_hora {args.preco_hora}")
        if not args.repo_hf:
            print("[ATENÇÃO] Sem --repo_hf o ponto de retomada está só nesta máquina, em " + str(pasta / PASTA_RETOMADA))
        sys.exit(SAIDA_PAROU)

    tempo_total = tempo_anterior + (time.time() - inicio_sessao)
    memoria_pico_gb = torch.cuda.max_memory_allocated() / 1e9
    custo_usd = args.preco_hora * tempo_total / 3600.0
    registro["concluido"] = True
    registro["passos_nao_finitos"] = passos_nao_finitos
    (pasta / "rodada.json").write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")
    (pasta_logs / f"{nome}.json").write_text(json.dumps(registro, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.repo_hf:
        enviar_hf(args.repo_hf, pasta, nome)  # leva o "concluido" (o roteiro do Kaggle lê isto)
    if passos_nao_finitos:
        print(f"[ATENÇÃO] {passos_nao_finitos} de {passo} passos tiveram perda não finita e foram pulados "
              f"({'normal em poucos passos com fp16' if escalonador.is_enabled() else 'investigue'}).")

    # ---- 5) Planilha --------------------------------------------------------
    melhor = next(e for e in registro["epocas"] if e["epoca"] == registro["melhor_epoca"])
    linha = {
        "data": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rodada": nome,
        "modelo": args.modelo,
        "seed": args.seed,
        "benignas_por_vul": args.benignas_por_vul,
        "arquivo_treino": Path(arquivo_treino).name,
        "parear_tamanho": "sim" if args.parear_tamanho else "nao",
        "n_vul": n_vul, "n_ben": len(seqs) - n_vul,
        "auc_tamanho_treino": round(auc_tamanho_treino, 4),
        "pareamento_dif_media_tokens": pareamento["dif_media_tokens"] if pareamento else "",
        "peso_vul": args.peso_vul,
        "epocas": args.epocas, "lr": args.lr, "lote": args.lote, "aquecimento": args.aquecimento,
        "lora_r": args.lora_r, "lora_alpha": args.lora_alpha, "lora_dropout": args.lora_dropout,
        "max_tokens": args.max_tokens, "cortadas": int(sum(cortadas)), "tokens_por_epoca": tokens_por_epoca,
        "parametros_treinaveis": n_treinaveis,
        "pareado_val_por_epoca": ";".join(str(e["pareado_ordenados_pct"]) for e in registro["epocas"]),
        "auc_validacao_por_epoca": ";".join(str(e["auc_validacao"]) for e in registro["epocas"]),
        "melhor_epoca": registro["melhor_epoca"], "criterio_melhor_epoca": "pareado_validacao_ajust",
        "pareado_val_melhor_pct": melhor["pareado_ordenados_pct"], "pareado_val_pares": melhor["pareado_pares"],
        "pareado_val_ajust_por_epoca": ";".join(str(e["pareado_ordenados_ajust_pct"]) for e in registro["epocas"]),
        "pareado_val_melhor_ajust_pct": melhor["pareado_ordenados_ajust_pct"],
        "pareado_val_margem_acaso": round(margem_do_acaso(melhor["pareado_pares"]), 2),
        "pareado_val_corr_tamanho_por_epoca": ";".join(str(e["pareado_corr_tamanho"]) for e in registro["epocas"]),
        "pareado_val_empatados_melhor": melhor["pareado_empatados"],
        "auc_validacao_melhor": melhor["auc_validacao"],
        "tokens_por_s": round(tokens_total / max(1.0, tempo_treino)),
        "memoria_modelo_gb": round(memoria_modelo_gb, 2), "memoria_pico_gb": round(memoria_pico_gb, 2),
        "tempo_treino_s": round(tempo_treino, 1), "tempo_total_s": round(tempo_total, 1),
        "gpu": gpu, "preco_hora_usd": args.preco_hora, "custo_total_usd": round(custo_usd, 4),
        "calculo": registro["calculo"], "sessoes": len(registro["sessoes"]),
        "passos_nao_finitos": passos_nao_finitos,
        "repo_hf": args.repo_hf,
        "depuracao": "sim" if depuracao else "nao",
        "observacoes": args.observacoes,
        "ambiente_confere": ambiente_confere,
        **{k: registro["ambiente"][k] or "" for k in ("torch", "cuda", "transformers", "tokenizers", "peft", "bitsandbytes")},
        "modelo_revisao": modelo_revisao,
        "dados_sha256": dados_sha256,
        "release_dados": release_dados,
    }
    arquivo_csv = Path("../resultados/treinos_etapa3.csv")
    arquivo_csv.parent.mkdir(parents=True, exist_ok=True)
    gravar_linha_csv(arquivo_csv, linha)

    print("\n================ TREINO CONCLUÍDO ================")
    print(f"Rodada: {nome}")
    margem = margem_do_acaso(melhor["pareado_pares"])
    print(f"Melhor época (pelo pareado da validação): {registro['melhor_epoca']}  "
          f"{melhor['pareado_ordenados_ajust_pct']}% de pares ordenados (empate = meio acerto; acaso 50% ± {margem:.1f}), "
          f"AUC={melhor['auc_validacao']}")
    if abs(melhor["pareado_ordenados_ajust_pct"] - 50.0) < margem:
        print("[LEIA] O pareado da validação está DENTRO do acaso: a escolha da época é ruído, não melhora. "
              "É o cenário-base previsto no protocolo (§11) — vale como resultado, não como falha.")
    elif melhor["pareado_ordenados_ajust_pct"] < 50.0 - margem:
        print("[LEIA] O pareado da validação está ABAIXO do acaso: o modelo dá nota maior à versão CORRIGIDA. "
              "É a marca de um atalho (no PrimeVul, o tamanho: o conserto costuma aumentar a função). "
              f"Veja a correlação nota × tamanho nos pares: {melhor['pareado_corr_tamanho']:+.2f} (só tamanho = +1).")
    print(f"Tempo total={tempo_total / 60:.1f} min  |  memória pico={memoria_pico_gb:.1f} GB  |  custo US$ {custo_usd:.2f}")
    print(f"Adaptadores em: {pasta}")
    print(f"Receita e perda por passo em: {pasta_logs / (nome + '.json')} e {arquivo_passos}")
    print(f"Linha gravada em: {arquivo_csv}")
    print(f"Próximo: python 07_avaliar_classificador.py --rodada {pasta} --preco_hora {args.preco_hora}")
    if args.preco_hora == 0:
        print("[ATENÇÃO] --preco_hora não informado: o custo saiu zerado.")
    if ambiente_confere != "sim":
        print(f"[ATENÇÃO] Ambiente fora da trava (ambiente_confere={ambiente_confere}): esta rodada serve só como teste.")


if __name__ == "__main__":
    main()
