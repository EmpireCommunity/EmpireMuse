# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.14-slim-trixie@sha256:c2aca8207dfb68e7d20fecb7fad7e145c5d79d2ff36712d416c144130606d71d
ARG JRE_IMAGE=eclipse-temurin:25.0.5_8-jre-resolute@sha256:b6e00330337143a2c1a20f1c1c693d4b6ce9a3c30ade8b9d03fc68cc9e3871e7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff

# -----------------------------------------------------------------------------
# Estágio JRE: Fornece o runtime Java 25 oficial do Eclipse Temurin (25.0.5+8, Ubuntu 26.04)
# -----------------------------------------------------------------------------
FROM ${JRE_IMAGE} AS jre-stage

# -----------------------------------------------------------------------------
# Estágio UV: Fornece os binários pré-compilados do uv
# -----------------------------------------------------------------------------
FROM ${UV_IMAGE} AS uv-stage

# -----------------------------------------------------------------------------
# Estágio 1: Download e validação criptográfica estrita dos binários Lavalink
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS lavalink-downloader

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /opt/lavalink

ARG LL_BINARIES_URL="https://github.com/EmpireCommunity/EmpireMuse-LL-binaries/releases/download/0.0.5"
ARG LAVALINK_JAR_SHA256="8cb801e591072c3689fafd71ccf571a95a4ead3cc35dfc045e157d763d89119a"
ARG LAVALINK_APPLICATION_YML_SHA256="39ca3e7813e0db338535b0e098dd084ea22c278bb74a8ddeac92f1fc65f8bb46"
ARG YT_PLUGIN_NAME="youtube-plugin-2be8e542d3f6f178e048dca565892684c2e40177.jar"
ARG YT_PLUGIN_SHA256="b062effdda6abeaa46913dfd1b5d5600120b65f239ce88f30948c7213a3ca1c0"
ARG LAVASRC_PLUGIN_NAME="lavasrc-plugin-4.8.3.jar"
ARG LAVASRC_PLUGIN_SHA256="4ec389bdae64fd381ee62fcdb902e15d9402823b1ad0b982bd5633619a07c1b3"
ARG LAVALINK_FILTER_PLUGIN_NAME="lavalink-2.7.1.jar"
ARG LAVALINK_FILTER_PLUGIN_SHA256="4d63a711fa43f0f8ee88006e63b03d24c571ff54ea73d25cba83453b172cbf51"
ARG SOUNDY_PLUGIN_NAME="soundy-plugin-1.1.0.jar"
ARG SOUNDY_PLUGIN_SHA256="9568b5930969346b1afba89df8c0c6d373c2b553e087af09fb3c190f252a3cc9"

RUN mkdir -p /opt/lavalink/plugins && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/Lavalink.jar" -o /opt/lavalink/Lavalink.jar && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/application.yml" -o /opt/lavalink/application.yml && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/${YT_PLUGIN_NAME}" -o "/opt/lavalink/plugins/${YT_PLUGIN_NAME}" && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/${LAVASRC_PLUGIN_NAME}" -o "/opt/lavalink/plugins/${LAVASRC_PLUGIN_NAME}" && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/${LAVALINK_FILTER_PLUGIN_NAME}" -o "/opt/lavalink/plugins/${LAVALINK_FILTER_PLUGIN_NAME}" && \
    curl --proto '=https' --tlsv1.2 -fSL --retry 3 "${LL_BINARIES_URL}/${SOUNDY_PLUGIN_NAME}" -o "/opt/lavalink/plugins/${SOUNDY_PLUGIN_NAME}" && \
    printf "%s  /opt/lavalink/Lavalink.jar\n%s  /opt/lavalink/application.yml\n%s  /opt/lavalink/plugins/%s\n%s  /opt/lavalink/plugins/%s\n%s  /opt/lavalink/plugins/%s\n%s  /opt/lavalink/plugins/%s\n" \
      "${LAVALINK_JAR_SHA256}" \
      "${LAVALINK_APPLICATION_YML_SHA256}" \
      "${YT_PLUGIN_SHA256}" "${YT_PLUGIN_NAME}" \
      "${LAVASRC_PLUGIN_SHA256}" "${LAVASRC_PLUGIN_NAME}" \
      "${LAVALINK_FILTER_PLUGIN_SHA256}" "${LAVALINK_FILTER_PLUGIN_NAME}" \
      "${SOUNDY_PLUGIN_SHA256}" "${SOUNDY_PLUGIN_NAME}" \
      > /tmp/checksums.txt && \
    sha256sum -c /tmp/checksums.txt && \
    rm -f /tmp/checksums.txt && \
    chmod -R u=rwX,go=rX /opt/lavalink

# -----------------------------------------------------------------------------
# Estágio 2: Compilação e isolamento das dependências Python via uv
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS python-builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential && \
    rm -rf /var/lib/apt/lists/*

COPY --from=uv-stage /uv /uvx /bin/

# Sem pip no venv: quem instala é o uv, com o lock e os hashes, só neste estágio.
RUN python -m venv --without-pip /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# O backend de build dos sdists do lock (tinydb-serialization) vem de build-constraints.txt, com versão e hash.
COPY requirements-lock.txt build-constraints.txt /tmp/
RUN uv pip install --python /opt/venv/bin/python --no-cache --require-hashes --build-constraint /tmp/build-constraints.txt -r /tmp/requirements-lock.txt

# -----------------------------------------------------------------------------
# Estágio 3: Imagem final de runtime (não-root, enxuta, código somente leitura)
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.source="https://github.com/EmpireCommunity/EmpireMuse" \
      org.opencontainers.image.documentation="https://github.com/EmpireCommunity/EmpireMuse/blob/main/CREDITS.md" \
      org.opencontainers.image.licenses="GPL-2.0-only" \
      org.opencontainers.image.title="EmpireMuse" \
      org.opencontainers.image.authors="EmpireCommunity"

# Instalar tini do repositório Debian e ca-certificates
RUN apt-get update && \
    apt-get install -y --no-install-recommends tini ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Copiar JRE 25 oficial do Eclipse Temurin (apenas /opt/java/openjdk)
COPY --from=jre-stage /opt/java/openjdk /opt/java/openjdk

# Copiar os binários do Lavalink validados
COPY --from=lavalink-downloader /opt/lavalink /opt/lavalink

# Copiar o ambiente virtual de dependências Python
COPY --from=python-builder /opt/venv /opt/venv

# Confiança de CAs: o certifi do lock é a referência. O ca-certificates do Debian (apt, sem versão fixa) e o cacerts da JRE só podem
# confiar em raízes que o certifi também tem (conferido por impressão digital SHA-256, não por nome). Quem RESTRINGE é isto, não o ENV:
# (1) no Debian, o que o certifi não tem é desativado em /etc/ca-certificates.conf antes de regenerar o repositório; (2) o build falha se
# sobrar qualquer raiz fora do certifi no bundle do Debian, em qualquer arquivo ou link de /etc/ssl/certs ou no cacerts da JRE (para a
# JRE, remova a raiz com `keytool -delete -cacerts -storepass changeit -alias <alias>`; o erro mostra o alias); (3) SSL_CERT_DIR aponta
# para um diretório vazio, para o OpenSSL não carregar nenhum CApath. O SSL_CERT_FILE só APONTA o Python para o certifi: ele soma ao
# CApath e não restringe nada sozinho; o Java ignora as duas variáveis e usa o cacerts da JRE (conferido aqui).
# "changeit" é a senha pública e padrão do cacerts, não um segredo. Lista vazia ou ilegível (keytool quebrado), a contagem da listagem
# diferente da do keytool, rótulo PEM que não seja CERTIFICATE ou base64 inválido também derrubam o build (scripts/check_ca_trust.py, saída 2).
# O caminho do certifi é fixo no ENV SSL_CERT_FILE (abaixo); o teste a seguir derruba o build se uma troca de Python o mover.
RUN --mount=type=bind,source=scripts/check_ca_trust.py,target=/tmp/check_ca_trust.py \
    set -e; \
    certifi_pem="$(/opt/venv/bin/python -I -c 'import certifi; print(certifi.where())')"; \
    test "$certifi_pem" = /opt/venv/lib/python3.14/site-packages/certifi/cacert.pem; \
    python3 -I /tmp/check_ca_trust.py --reference "$certifi_pem" --prune-conf /etc/ca-certificates.conf --certs-dir /usr/share/ca-certificates; \
    update-ca-certificates --fresh; \
    keytool=/opt/java/openjdk/bin/keytool; \
    expected="$("$keytool" -list -cacerts -storepass changeit | sed -n 's/^Your keystore contains \([0-9][0-9]*\) entr.*$/\1/p')"; \
    "$keytool" -list -cacerts -storepass changeit -rfc > /tmp/jre-cacerts.pem; \
    listed="$(grep -c -e '-----BEGIN CERTIFICATE-----' /tmp/jre-cacerts.pem || true)"; \
    test -n "$expected" && test "$expected" = "$listed" || { echo "cacerts da JRE: o keytool conta '$expected' entradas e a listagem tem '$listed'; a conferência não é confiável." >&2; exit 1; }; \
    python3 -I /tmp/check_ca_trust.py --reference "$certifi_pem" \
      --store debian=/etc/ssl/certs/ca-certificates.crt --store jre=/tmp/jre-cacerts.pem \
      --store-dir capath=/etc/ssl/certs --skip ca-certificates.crt; \
    rm -f /tmp/jre-cacerts.pem; \
    mkdir -p /etc/ssl/empiremuse-capath-vazio; \
    chown root:root /etc/ssl/empiremuse-capath-vazio; \
    chmod 0755 /etc/ssl/empiremuse-capath-vazio


# Sem pip na imagem final: nada instala pacotes em runtime (as dependências vêm do lock, com hash, no estágio python-builder).
# Tira o pip do Python da imagem base e o ensurepip, que traz uma wheel do pip. O teste no fim derruba o build se o pip
# ainda puder ser importado, em qualquer dos dois interpretadores.
RUN rm -rf /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.14 \
      /usr/local/lib/python3.14/site-packages/pip /usr/local/lib/python3.14/site-packages/pip-*.dist-info \
      /usr/local/lib/python3.14/ensurepip && \
    ! /usr/local/bin/python3 -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pip') else 1)" && \
    ! /opt/venv/bin/python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pip') else 1)"

# Criar usuário não-root fixo com nologin e preparar diretórios de dados e código.
# /run/empiremuse-updater é o diretório do socket do proxy de atualização (docs/guides/auto-update.md): dono 10002 (o
# proxy), grupo 10001 (o bot) e modo 0750, então o bot só atravessa o diretório e escreve no socket, sem poder apagá-lo
# nem trocá-lo. O volume nomeado herda esse dono e modo na primeira montagem.
RUN groupadd -g 10001 empiremuse && \
    useradd -u 10001 -g empiremuse -m -d /home/empiremuse -s /usr/sbin/nologin empiremuse && \
    mkdir -p /data /app /run/empiremuse-updater && \
    chown -R empiremuse:empiremuse /data && \
    chown 10002:10001 /run/empiremuse-updater && \
    chmod 0750 /run/empiremuse-updater && \
    chmod -R u=rwX,go=rX /opt/lavalink

# Copiar os arquivos do código do bot como root (somente leitura para o usuário da app)
WORKDIR /app
COPY empiremuse/ ./empiremuse/
COPY main.py ./
COPY assets/ ./assets/
COPY data/ ./data/
COPY requirements.txt ./
COPY requirements-lock.txt ./
COPY LICENSE ./
COPY CREDITS.md ./
RUN chmod -R a+rX /app

# O runtime opera a partir do volume /data para que arquivos em cwd caiam em /data
WORKDIR /data

# Versão do bot dentro da imagem (X.Y.Z); o release.yml passa a da tag. "dev" é a imagem montada à mão, sem versão.
# Declarado aqui, depois dos RUN, para uma versão nova não invalidar o cache das camadas acima.
ARG EMPIREMUSE_VERSION=dev

# Variáveis de ambiente operacionais do container
ENV PATH="/opt/venv/bin:/opt/java/openjdk/bin:$PATH" \
    PYTHONPATH=/app \
    JAVA_HOME=/opt/java/openjdk \
    EMPIREMUSE_HOME=/data \
    RUN_LOCAL_LAVALINK=true \
    LAVALINK_OFFLINE=true \
    LAVALINK_JAVA_PATH=/opt/java/openjdk/bin/java \
    LAVALINK_HOME=/opt/lavalink \
    PORT=6000 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    EMPIREMUSE_VERSION=${EMPIREMUSE_VERSION} \
    EMPIREMUSE_HEALTH_FILE=/tmp/empiremuse.health \
    PYTHONSAFEPATH=1 \
    SSL_CERT_FILE=/opt/venv/lib/python3.14/site-packages/certifi/cacert.pem \
    SSL_CERT_DIR=/etc/ssl/empiremuse-capath-vazio

USER 10001:10001
VOLUME ["/data"]
EXPOSE 6000

# Saúde por heartbeat: o bot só renova o arquivo com todos os bots prontos e, havendo nós, ao menos um disponível
# (empiremuse/health.py). O PYTHONSAFEPATH impede o "-m" de pôr o cwd (/data, gravável) no topo do sys.path.
HEALTHCHECK --interval=15s --timeout=5s --start-period=180s --start-interval=5s --retries=3 \
    CMD ["python", "-m", "empiremuse.health"]

ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "empiremuse"]
