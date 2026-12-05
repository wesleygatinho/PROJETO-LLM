"""
kaggle_sessao.py — roda a verificação da implementação no 3B no Kaggle (placas T4 grátis), sessão após sessão.

Por que existe: a sessão do Kaggle morre em 12 h e cada braço leva mais que isso numa T4. Este roteiro olha
no Hugging Face em que ponto cada braço está, continua de onde parou (06 --retomar) e para sozinho antes do
limite, deixando tudo salvo no Hugging Face. Na sessão seguinte, rode a mesma coisa de novo, até a tabela do
fim mostrar os três braços como "avaliado".

Braços (os mesmos do sessao_verificacao_3b.sh; regra de leitura no fim de ../resultados/NOTAS_etapa3.md):
  A  treino com pares (vulnerável + a sua versão corrigida), lr 2e-4
  B  1:1 com benignas de mesmo tamanho, lr 2e-5
  C  1:1 com benignas de mesmo tamanho, lr 5e-5
Com 2 placas (T4 x2), A e B rodam juntos, um em cada; C entra na placa que ficar livre primeiro.
A T4 não tem bf16: o treino e a avaliação usam fp16 (coluna "calculo" das planilhas).

Uso, numa célula do notebook (passo a passo no README, seção "Verificação do 3B no Kaggle"):
  python kaggle_sessao.py --repo_hf USUARIO/etapa3-adaptadores --depuracao   # 1ª vez: confere o fluxo
  python kaggle_sessao.py --repo_hf USUARIO/etapa3-adaptadores               # as sessões de verdade

O que sai: adaptadores e pontos de retomada no Hugging Face (repositório privado); as linhas novas das
planilhas, os logs e a saída de cada script em /kaggle/working/saida (baixe no fim de cada sessão) e uma cópia
disso no Hugging Face, em kaggle_saida/<data>/.
"""

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

INICIO = time.time()
AQUI = Path(__file__).resolve().parent
DADOS = AQUI.parent / "dados"
ADAPTERS = AQUI.parent / "adapters"
LOGS = AQUI.parent / "logs"
RESULTADOS = AQUI.parent / "resultados"
PLANILHAS = ("treinos_etapa3.csv", "resultados_etapa3.csv")
ARQUIVOS_DADOS = ("primevul_train.jsonl", "primevul_train_paired.jsonl", "primevul_valid.jsonl",
                  "primevul_valid_paired.jsonl", "primevul_test.jsonl", "primevul_test_paired.jsonl")
# Só as bibliotecas do treino vêm da trava; numpy, pandas e scikit-learn ficam as do Kaggle (não mudam as contas).
LIBS_DA_TRAVA = ("transformers", "tokenizers", "accelerate", "safetensors", "huggingface_hub", "peft", "bitsandbytes")
SAIDA_PAROU = 3  # o 06 sai com isto quando para por tempo (ver --parar_apos_horas)
MARCA_AVALIADO = "avaliacao_nf4.json"
PY = sys.executable

BRACOS = {
    "A": {"prefixo": "etapa3_Qwen2.5-Coder-3B_benpar", "obs": "verificacao 3B: treino com pares (Kaggle)",
          "args": ["--benignas_por_vul", "par"]},
    "B": {"prefixo": "etapa3_Qwen2.5-Coder-3B_ben1tam_lr2e-05", "obs": "verificacao 3B: lr 2e-5 (Kaggle)",
          "args": ["--benignas_por_vul", "1", "--parear_tamanho", "--lr", "2e-5"]},
    "C": {"prefixo": "etapa3_Qwen2.5-Coder-3B_ben1tam_lr5e-05", "obs": "verificacao 3B: lr 5e-5 (Kaggle)",
          "args": ["--benignas_por_vul", "1", "--parear_tamanho", "--lr", "5e-5"]},
}
# Milhões de tokens por época de cada braço (A: README; B e C: iguais ao terceiro braço, 5,0 h a 1.631 tokens/s
# por 3 épocas). Só para a estimativa de tempo que a depuração imprime.
TOKENS_POR_EPOCA_M = {"A": 7.8, "B": 9.8, "C": 9.8}


def horas_passadas():
    return (time.time() - INICIO) / 3600.0


def pasta_saida():
    return Path("/kaggle/working/saida") if Path("/kaggle/working").exists() else AQUI.parent / "saida_kaggle"


# ----------------------------------------------------------------------------
# Preparação: bibliotecas, token, dados
# ----------------------------------------------------------------------------
def instalar_bibliotecas():
    trava = {}
    for linha in (AQUI / "requisitos_travados.txt").read_text(encoding="utf-8").splitlines():
        if "==" in linha and not linha.startswith("#"):
            nome, v = linha.split("==", 1)
            trava[nome.strip()] = v.strip()
    pacotes = [f"{n}=={trava[n]}" for n in LIBS_DA_TRAVA if n in trava]
    print("Instalando as versões travadas: " + " ".join(pacotes))
    subprocess.check_call([PY, "-m", "pip", "install", "-q", *pacotes])


def pegar_token():
    if os.environ.get("HF_TOKEN"):
        return
    try:
        from kaggle_secrets import UserSecretsClient
        os.environ["HF_TOKEN"] = UserSecretsClient().get_secret("HF_TOKEN")
    except Exception as erro:
        raise SystemExit("[ERRO] Sem token do Hugging Face. No notebook: Add-ons > Secrets > crie HF_TOKEN "
                         f"(token com permissão de escrita) e ative-o para este notebook. Detalhe: {erro}")


def preparar_dados(origem):
    """Copia os .jsonl de um Dataset do Kaggle (sem cota do Google Drive) ou, sem ele, baixa do Drive.
    Nos dois casos, o 00 confere se é a release original antes de treinar."""
    DADOS.mkdir(parents=True, exist_ok=True)
    if not origem:
        achados = sorted(Path("/kaggle/input").glob("**/primevul_train_paired.jsonl")) if Path("/kaggle/input").exists() else []
        origem = str(achados[0].parent) if achados else ""
    if origem:
        print(f"Dados: copiando de {origem}")
        for nome in ARQUIVOS_DADOS:
            if not (DADOS / nome).exists():
                shutil.copyfile(Path(origem) / nome, DADOS / nome)
        cmd = [PY, "00_baixar_primevul.py", "--release", "original", "--so_conferir"]
    else:
        print("Dados: nenhum Dataset com o PrimeVul anexado; baixando do Google Drive oficial.")
        cmd = [PY, "00_baixar_primevul.py", "--release", "original"]
    if subprocess.run(cmd, cwd=AQUI).returncode != 0:
        raise SystemExit("[ERRO] Os dados não são a release original do PrimeVul. Resolva antes de treinar.")


def contar_gpus():
    r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True)
    gpus = [l for l in r.stdout.splitlines() if l.startswith("GPU ")]
    if not gpus:
        raise SystemExit("[ERRO] Nenhuma GPU. No notebook: Settings > Accelerator > GPU T4 x2.")
    for l in gpus:
        print("  " + l)
    return len(gpus)


# ----------------------------------------------------------------------------
# Em que ponto cada braço está (lido do Hugging Face)
# ----------------------------------------------------------------------------
def situacao_dos_bracos(repo):
    """{braço: (situação, nome da rodada)}. Situação: novo, em andamento, treinado ou avaliado.
    Olha a rodada mais recente de cada braço que tenha algo aproveitável; as de depuração ficam de fora."""
    from huggingface_hub import HfApi, hf_hub_download
    try:
        from huggingface_hub.errors import RepositoryNotFoundError
    except ImportError:
        from huggingface_hub.utils import RepositoryNotFoundError
    try:
        arquivos = HfApi().list_repo_files(repo)
    except RepositoryNotFoundError:
        arquivos = []
    pastas = {}
    for f in arquivos:
        if "/" in f:
            topo, resto = f.split("/", 1)
            pastas.setdefault(topo, set()).add(resto)
    situacao = {}
    for b, cfg in BRACOS.items():
        candidatas = sorted(p for p in pastas if p.startswith(cfg["prefixo"] + "_s1_") and not p.endswith("_depuracao"))
        situacao[b] = ("novo", None)
        for p in reversed(candidatas):
            arqs = pastas[p]
            if MARCA_AVALIADO in arqs:
                situacao[b] = ("avaliado", p)
                break
            if "rodada.json" in arqs:
                reg = json.loads(Path(hf_hub_download(repo, f"{p}/rodada.json")).read_text(encoding="utf-8"))
                if reg.get("concluido"):
                    situacao[b] = ("treinado", p)
                    break
            if "retomada/estado.pt" in arqs:
                situacao[b] = ("em andamento", p)
                break
    return situacao


def imprimir_situacao(situacao, titulo):
    print(f"\n---- {titulo} ----")
    for b, (s, nome) in situacao.items():
        print(f"  {b}: {s:13s} {nome or ''}")


# ----------------------------------------------------------------------------
# Rodar os scripts
# ----------------------------------------------------------------------------
def rodar(cmd, gpu, arquivo_log):
    """Roda um script numa placa só, com a saída num arquivo (duas placas ao mesmo tempo embaralhariam a tela)."""
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": str(gpu), "PYTHONUNBUFFERED": "1", "TQDM_MININTERVAL": "60",
           "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"}  # menos memória perdida em fragmentos
    with open(arquivo_log, "a", encoding="utf-8") as f:
        f.write(f"\n[{datetime.now():%H:%M}] $ {' '.join(cmd)}\n")
        f.flush()
        return subprocess.run(cmd, cwd=AQUI, env=env, stdout=f, stderr=subprocess.STDOUT).returncode


def rodada_local_mais_nova(prefixo, depuracao=False):
    pastas = sorted(p for p in ADAPTERS.glob(prefixo + "_s1_*") if p.name.endswith("_depuracao") == depuracao)
    return pastas[-1].name if pastas else None


def marcar_avaliado(repo, nome, gpu):
    from huggingface_hub import HfApi
    marca = ADAPTERS / nome / MARCA_AVALIADO
    marca.write_text(json.dumps({"data": datetime.now().strftime("%Y-%m-%d %H:%M"), "gpu": gpu}), encoding="utf-8")
    HfApi().upload_file(path_or_fileobj=str(marca), path_in_repo=f"{nome}/{MARCA_AVALIADO}", repo_id=repo,
                        commit_message=f"{nome}: avaliado (nf4)")


def tocar_braco(b, situacao, nome, gpu, a, saida):
    """Leva um braço o mais longe possível nesta sessão. Devolve o que aconteceu."""
    cfg = BRACOS[b]
    log = saida / f"braco_{b}.out"
    if situacao in ("novo", "em andamento"):
        resta = a.horas - horas_passadas() - a.folga_h
        if resta < 0.5:
            return "sem tempo nesta sessão"
        comum = ["--repo_hf", a.repo_hf, "--preco_hora", str(a.preco_hora), "--parar_apos_horas", f"{resta:.2f}",
                 "--tokens_por_passo", str(a.tokens_por_passo)]
        if situacao == "novo":
            cmd = [PY, "06_treinar_qlora.py", *cfg["args"], "--epocas", "3", "--seed", "1", *comum,
                   "--observacoes", cfg["obs"]]
        else:
            cmd = [PY, "06_treinar_qlora.py", "--retomar", f"hf:{a.repo_hf}/{nome}", *comum]
        print(f"[{datetime.now():%H:%M}] {b} na GPU {gpu}: treino ({situacao}), até {resta:.1f} h. Saída: {log}")
        rc = rodar(cmd, gpu, log)
        if rc == SAIDA_PAROU:
            return "pausado (continua na próxima sessão)"
        if rc != 0:
            return f"ERRO no treino (código {rc}; veja {log.name})"
        nome = nome or rodada_local_mais_nova(cfg["prefixo"])
    if a.horas - horas_passadas() < a.horas_avaliacao:
        return "treinado (a avaliação fica para a próxima sessão)"
    rodada = str(ADAPTERS / nome) if (ADAPTERS / nome / "rodada.json").exists() else f"hf:{a.repo_hf}/{nome}"
    print(f"[{datetime.now():%H:%M}] {b} na GPU {gpu}: avaliação no teste. Saída: {log}")
    rc = rodar([PY, "07_avaliar_classificador.py", "--rodada", rodada, "--preco_hora", str(a.preco_hora),
                "--tokens_por_lote", str(a.tokens_por_lote), "--observacoes", cfg["obs"]], gpu, log)
    if rc != 0:
        return f"ERRO na avaliação (código {rc}; veja {log.name})"
    (ADAPTERS / nome).mkdir(parents=True, exist_ok=True)
    marcar_avaliado(a.repo_hf, nome, gpu)
    return "avaliado"


def sessao(a, n_gpus, saida):
    situacao = situacao_dos_bracos(a.repo_hf)
    imprimir_situacao(situacao, "Situação no começo da sessão")
    fila = [b for b in a.bracos if situacao[b][0] != "avaliado"]
    if not fila:
        print("\nOs braços pedidos já estão avaliados. Nada a fazer.")
        return situacao
    trava = threading.Lock()
    resultado = {}

    def trabalhador(gpu):
        while True:
            with trava:
                if not fila:
                    return
                b = fila.pop(0)
            r = tocar_braco(b, *situacao[b], gpu, a, saida)
            resultado[b] = r
            print(f"[{datetime.now():%H:%M}] {b}: {r}")
            if r.startswith(("pausado", "sem tempo", "treinado (a avaliação")):
                return  # esta placa não tem mais tempo nesta sessão

    threads = [threading.Thread(target=trabalhador, args=(g,)) for g in range(n_gpus)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("\n---- O que aconteceu nesta sessão ----")
    for b in a.bracos:
        if b in resultado:
            print(f"  {b}: {resultado[b]}")
        elif situacao[b][0] == "avaliado":
            print(f"  {b}: já estava avaliado")
        else:
            print(f"  {b}: não chegou a vez nesta sessão (as placas ficaram sem tempo)")
    final = situacao_dos_bracos(a.repo_hf)
    imprimir_situacao(final, "Situação no fim da sessão")
    return final


# ----------------------------------------------------------------------------
# Depuração: confere o fluxo inteiro, inclusive a parada e a retomada, em poucos minutos
# ----------------------------------------------------------------------------
def depuracao(a, saida):
    log = saida / "depuracao.out"
    prefixo = BRACOS["A"]["prefixo"]
    print(f"Depuração na GPU 0 (saída em {log}).")
    print("1/3: treino com 200 pares, parando logo depois do 1º passo de propósito...")
    rc = rodar([PY, "06_treinar_qlora.py", "--benignas_por_vul", "par", "--limite_treino", "400", "--epocas", "2",
                "--seed", "1", "--parar_apos_horas", "0.0001", "--repo_hf", a.repo_hf,
                "--tokens_por_passo", str(a.tokens_por_passo)], 0, log)
    nome = rodada_local_mais_nova(prefixo, depuracao=True)
    if rc != SAIDA_PAROU or not nome:
        raise SystemExit(f"[ERRO] A parada por tempo não funcionou (código {rc}). Veja {log}.")
    print(f"2/3: retomando {nome} a partir do Hugging Face até o fim das 2 épocas...")
    rc = rodar([PY, "06_treinar_qlora.py", "--retomar", f"hf:{a.repo_hf}/{nome}", "--repo_hf", a.repo_hf,
                "--tokens_por_passo", str(a.tokens_por_passo)], 0, log)
    if rc != 0:
        raise SystemExit(f"[ERRO] A retomada falhou (código {rc}). Veja {log}.")
    print("3/3: avaliação com 200 funções de cada arquivo...")
    rc = rodar([PY, "07_avaliar_classificador.py", "--rodada", str(ADAPTERS / nome), "--limite", "200",
                "--tokens_por_lote", str(a.tokens_por_lote)], 0, log)
    if rc != 0:
        raise SystemExit(f"[ERRO] A avaliação falhou (código {rc}). Veja {log}.")
    reg = json.loads((ADAPTERS / nome / "rodada.json").read_text(encoding="utf-8"))
    tok_s = sum(e["tokens_por_s"] for e in reg["epocas"]) / len(reg["epocas"])
    print("\n================ DEPURAÇÃO OK ================")
    print(f"Parada e retomada funcionaram ({len(reg['sessoes'])} sessões na mesma rodada). Contas em {reg['calculo']}.")
    print(f"Pareado da validação por época: {[e['pareado_ordenados_ajust_pct'] for e in reg['epocas']]} "
          f"(com 200 pares de depuração não quer dizer nada; só não pode ser NaN)")
    print(f"Velocidade nesta placa: ~{tok_s:.0f} tokens/s (a A40 fazia ~1.600 no 3B).")
    for b, m in TOKENS_POR_EPOCA_M.items():
        print(f"  Braço {b}: ~{3 * m * 1e6 / tok_s / 3600:.0f} h de treino (3 épocas), mais a avaliação")
    print("Estimativa grosseira: a depuração mede funções curtas e o começo é mais lento. Confira o tokens/s "
          "real na primeira sessão (arquivo braco_A.out).")


# ----------------------------------------------------------------------------
# Saída: o que levar para o repositório
# ----------------------------------------------------------------------------
def contar_linhas(planilha):
    arquivo = RESULTADOS / planilha
    if not arquivo.exists():
        return 0
    with arquivo.open(newline="", encoding="utf-8") as f:
        return sum(1 for _ in csv.DictReader(f))


def juntar_saida(saida, linhas_antes, repo):
    """Linhas novas das planilhas e logs desta sessão em saida/, e uma cópia no Hugging Face."""
    for planilha, n0 in linhas_antes.items():
        arquivo = RESULTADOS / planilha
        if not arquivo.exists():
            continue
        with arquivo.open(newline="", encoding="utf-8") as f:
            leitor = csv.DictReader(f)
            campos, novas = leitor.fieldnames, list(leitor)[n0:]
        if novas:
            with (saida / f"novas_linhas_{planilha}").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=campos)
                w.writeheader()
                w.writerows(novas)
    (saida / "logs").mkdir(exist_ok=True)
    for arq in LOGS.glob("*"):
        if arq.is_file() and arq.stat().st_mtime >= INICIO:
            shutil.copyfile(arq, saida / "logs" / arq.name)
    try:
        from huggingface_hub import HfApi
        destino = f"kaggle_saida/{datetime.fromtimestamp(INICIO):%Y%m%d_%H%M%S}"
        HfApi().upload_folder(repo_id=repo, folder_path=str(saida), path_in_repo=destino,
                              commit_message="saída de uma sessão do Kaggle")
        print(f"Cópia da saída no Hugging Face: {repo}/{destino}")
    except Exception as erro:
        print(f"[ATENÇÃO] Não consegui enviar a saída ao Hugging Face ({erro}). Baixe {saida} antes de fechar.")
    print(f"\nLeve para o repositório (03_experimentos): as planilhas novas_linhas_*.csv (acrescente as linhas em "
          f"resultados/) e a pasta logs/ — tudo em {saida}.")


def main():
    ap = argparse.ArgumentParser(description="Verificação do 3B no Kaggle, sessão após sessão.")
    ap.add_argument("--repo_hf", required=True, help="usuario/repositorio PRIVADO no Hugging Face (o mesmo de sempre)")
    ap.add_argument("--dados", default="", help="pasta com os 6 .jsonl do PrimeVul original (padrão: procura em /kaggle/input)")
    ap.add_argument("--bracos", default="ABC", help="quais braços rodar, na ordem (padrão: ABC)")
    ap.add_argument("--horas", type=float, default=11.0,
                    help="horas que esta sessão pode usar (o Kaggle corta em 12; deixe folga para enviar tudo)")
    ap.add_argument("--folga_h", type=float, default=0.75,
                    help="o treino para esta folga antes de --horas: dá tempo da checagem do fim da época e do envio")
    ap.add_argument("--horas_avaliacao", type=float, default=2.5,
                    help="só começa a avaliação no teste se sobrar pelo menos isto (na T4 ela leva perto de 2 h)")
    ap.add_argument("--preco_hora", type=float, default=0.0, help="Kaggle é grátis: 0")
    ap.add_argument("--tokens_por_passo", type=int, default=8192,
                    help="só memória: pedaço do lote no treino (a A40 usava 16384; na T4 de 15 GB isso estourou)")
    ap.add_argument("--tokens_por_lote", type=int, default=16384, help="só memória: tokens por lote na avaliação")
    ap.add_argument("--depuracao", action="store_true", help="só confere o fluxo (parada, retomada, avaliação)")
    ap.add_argument("--pular_instalacao", action="store_true", help="não reinstala as bibliotecas da trava")
    a = ap.parse_args()
    a.bracos = [b for b in a.bracos.upper() if b in BRACOS]

    saida = pasta_saida()
    saida.mkdir(parents=True, exist_ok=True)
    print(f"Sessão começou às {datetime.now():%H:%M}. Limite usado: {a.horas} h.")
    n_gpus = contar_gpus()
    if not a.pular_instalacao:
        instalar_bibliotecas()
    pegar_token()
    preparar_dados(a.dados)
    linhas_antes = {p: contar_linhas(p) for p in PLANILHAS}
    try:
        if a.depuracao:
            depuracao(a, saida)
        else:
            sessao(a, n_gpus, saida)
    finally:
        juntar_saida(saida, linhas_antes, a.repo_hf)
        print(f"Sessão terminou às {datetime.now():%H:%M} ({horas_passadas():.1f} h).")


if __name__ == "__main__":
    main()
