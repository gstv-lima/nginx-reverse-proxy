# reverse-proxy

Camada centralizada de publicacao de servicos Docker. Um unico Nginx recebe todo
o trafego externo (portas 80 e 443) e encaminha cada dominio para o container
correto, sem que os projetos precisem saber que o proxy existe.

Publicar uma aplicacao nova e um comando:

```bash
proxy add
```

```text
Service name: projeto-a
Container: projeto-a-frontend
Internal port: 5050
Domain: projeto-a.example.com
Enable HTTPS (Let's Encrypt)? [Y/n]: y

Publishing projeto-a
  ok   container 'projeto-a-frontend' found (running)
  ok   'projeto-a-frontend' connected to network 'proxy'
  ok   projeto-a-frontend:5050 answered from the proxy network
  ok   certificate issued for projeto-a.example.com

Service successfully published.

  URL:
  https://projeto-a.example.com
  -> projeto-a-frontend:5050
```

Nenhum arquivo `.conf` e editado a mao, nenhum projeto e alterado.

---

## Arquitetura

```text
                        INTERNET
                           |
                     HTTP 80 / HTTPS 443
                           |
                     +-----------+
                     |   NGINX   |   <- unico container com portas no host
                     |   PROXY   |
                     +-----+-----+
                           |
                     rede "proxy"
                     +-----+-----+
                     |           |
              projeto-a-frontend  projeto-b
                     |           |
          projeto-a-internal   projeto-b-internal
              |         |             |
           backend   database        app
```

Cada projeto mantem a propria rede privada. Somente o container que precisa ser
publicado ganha uma segunda interface na rede compartilhada `proxy`; backend e
banco de dados continuam acessiveis apenas pela rede interna do projeto.

Componentes:

| Camada | Responsabilidade |
| --- | --- |
| `nginx/` | Configuracao base, snippets e os arquivos gerados (`nginx/sites/`) |
| `docker-compose.yml` | Sobe o Nginx, unico stack com portas publicadas no host |
| `src/proxy_cli/` | CLI `proxy`: registro, geracao de config, Docker e certificados |
| `data/proxy.db` | Registro persistente dos servicos publicados (SQLite) |

O banco SQLite e a fonte da verdade. A configuracao do Nginx e **sempre**
regenerada a partir dele, entao os arquivos em `nginx/sites/` podem ser
descartados e reconstruidos a qualquer momento com `proxy sync`.

---

## Instalacao

Requisito: apenas Docker (com o plugin Compose). Nao e preciso Python no host -
a CLI roda inteiramente dentro de um container. A configuracao gerada usa
`http2 on` e `ssl_reject_handshake`, entao a imagem do Nginx precisa ser 1.25
ou mais nova (a padrao, `nginx:stable-alpine`, atende).

```bash
git clone <este-repositorio> /opt/reverse-proxy
cd /opt/reverse-proxy
./install.sh
```

O script builda a imagem da CLI ([Dockerfile](Dockerfile)) e instala em
`/usr/local/bin/proxy` um launcher fino: um script bash que so faz `docker run`
dessa imagem, montando o socket do Docker e o diretorio do projeto. Nenhum
pacote Python e instalado no host - `proxy` e, na pratica, um atalho para:

```bash
docker run --rm -it \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /opt/reverse-proxy:/app \
  -e PROXY_HOST_DIR=/opt/reverse-proxy \
  --user "$(id -u):$(id -g)" --group-add <gid do docker.sock> \
  reverse-proxy-cli:latest "$@"
```

Em seguida, ajuste `.env` se necessario e suba o proxy:

```bash
proxy up
```

Para atualizar depois de um `git pull`, rode `./install.sh` de novo - ele
reconstroi a imagem e sobrescreve o launcher. Para desinstalar:
`sudo rm /usr/local/bin/proxy` e remova o diretorio.

### Por que a CLI roda em container

`proxy up` / `proxy down` / `proxy init` precisam, eles proprios, rodar
`docker compose` para gerenciar o stack do Nginx - inclusive quando a CLI que
os executa esta rodando dentro de um container (Docker-outside-of-Docker: o
container da CLI fala com o **socket do host**, entao qualquer bind mount que
ele pedir e criado pelo daemon do host, nao pelo container). Por isso a imagem
da CLI embarca o cliente `docker` + o plugin `compose` (extraidos da imagem
oficial `docker:27-cli`), e por isso `docker-compose.yml` usa
`${PROXY_HOST_DIR:-.}` nos volumes do Nginx em vez de `./`: com a variavel
definida (o launcher sempre define), os bind mounts apontam para o caminho
real no host, nao para `/app` dentro do container da CLI. Sem ela (compose
chamado direto do host), o comportamento e identico ao de sempre, relativo ao
diretorio atual.

### Configuracao (`.env`)

| Variavel | Padrao | Descricao |
| --- | --- | --- |
| `PROXY_HOST_DIR` | `.` | Caminho absoluto do projeto no host; o launcher define sozinho |
| `PROXY_NETWORK` | `proxy` | Rede Docker compartilhada |
| `NGINX_CONTAINER` | `reverse-proxy-nginx` | Nome do container do proxy |
| `NGINX_IMAGE` | `nginx:stable-alpine` | Imagem do Nginx |
| `HTTP_BIND` / `HTTPS_BIND` | `0.0.0.0` | Interface do host onde o proxy escuta |
| `HTTP_PORT` / `HTTPS_PORT` | `80` / `443` | Portas publicadas no host |
| `CERTBOT_IMAGE` | `certbot/certbot:latest` | Imagem usada para emitir certificados |
| `ACME_EMAIL` | vazio | E-mail padrao do Let's Encrypt |
| `ACME_STAGING` | `0` | `1` usa o ambiente de testes do Let's Encrypt |

O mesmo arquivo e lido pelo Docker Compose e pela CLI, entao os dois nunca
divergem.

---

## Uso

### Publicar um servico

Modo interativo (pergunta apenas o necessario):

```bash
proxy add
```

Modo direto, util em scripts e CI:

```bash
proxy add projeto-a \
  --container projeto-a-frontend \
  --port 5050 \
  --domain projeto-a.example.com \
  --https --yes
```

O que a CLI faz, nessa ordem:

1. valida nome, container, porta e dominio;
2. verifica se o container existe e esta rodando;
3. conecta o container a rede `proxy`, se ainda nao estiver;
4. testa se a porta responde de dentro da rede do proxy;
5. grava o servico no registro;
6. gera a configuracao do Nginx;
7. roda `nginx -t` e, se falhar, restaura a configuracao anterior;
8. recarrega o Nginx com `nginx -s reload` (sem derrubar conexoes);
9. emite o certificado, se HTTPS foi pedido, e recarrega de novo;
10. mostra a URL publica.

Opcoes principais de `proxy add`:

| Opcao | Efeito |
| --- | --- |
| `--path /api` | Publica em um prefixo, permitindo varios servicos no mesmo dominio |
| `--strip-prefix` | Remove o prefixo antes de repassar para a aplicacao |
| `--websocket` | Habilita upgrade de WebSocket e timeouts longos |
| `--https` | Atalho para `--tls letsencrypt` |
| `--tls selfsigned` | Certificado autoassinado (ambiente interno ou testes) |
| `--tls custom --cert-file ... --key-file ...` | Certificado proprio |
| `--no-force-https` | Continua atendendo HTTP alem de HTTPS |
| `--max-body-size 200m` | Ajusta `client_max_body_size` do servico |
| `--yes` | Nao faz perguntas |

### Comandos

```bash
proxy init                 # cria a rede compartilhada e o estado local
proxy up                   # sobe o Nginx e aplica o registro
proxy down                 # para o Nginx
proxy add [nome]           # publica um servico
proxy list                 # lista os servicos publicados
proxy show <nome>          # detalhes de um servico (--config mostra o .conf gerado)
proxy remove <nome>        # remove o servico, a config, o certificado e a rede
proxy reload               # valida e recarrega o Nginx
proxy sync                 # regenera toda a configuracao a partir do registro
proxy status               # saude do proxy, dos upstreams e dos certificados
proxy logs [nome]          # logs do proxy ou do servico (-f, -n, --errors)
proxy containers           # containers disponiveis e portas expostas
proxy cert issue <nome>    # habilita HTTPS em um servico ja publicado
proxy cert renew           # renova os certificados e recarrega o Nginx
proxy cert list            # certificados e datas de expiracao
```

Exemplo de `proxy list`:

```text
NAME       CONTAINER           PORT  DOMAIN                  HTTPS  WS
projeto-a  projeto-a-frontend  5050  projeto-a.example.com   yes    no
projeto-b  projeto-b           8080  projeto-b.example.com   yes    yes
```

E de `proxy status`:

```text
Proxy
  home       /opt/reverse-proxy
  network    proxy (ok)
  nginx      reverse-proxy-nginx (running)
  ports      0.0.0.0:80, 0.0.0.0:443
  config     valid

Services (2)
NAME       URL                             UPSTREAM               UPSTREAM STATE  CERTIFICATE
projeto-a  https://projeto-a.example.com   projeto-a-frontend:5050  up            Nov 19 00:43:13 2026 GMT
projeto-b  https://projeto-b.example.com   projeto-b:8080           up            Nov 19 00:43:13 2026 GMT
```

### Varios servicos no mesmo dominio

```bash
proxy add site --container site-web  --port 3000 --domain example.com
proxy add api  --container site-api  --port 8000 --domain example.com --path /api --strip-prefix
```

Os dois viram `location` no mesmo `server` block. O TLS pertence ao dominio: o
segundo servico herda automaticamente o certificado do primeiro.

### HTTPS

```bash
# na publicacao
proxy add projeto-a -c projeto-a -p 5050 -d projeto-a.example.com --https

# depois, em um servico ja publicado
proxy cert issue projeto-a --email voce@example.com
```

O desafio HTTP-01 e respondido pelo proprio Nginx em
`/.well-known/acme-challenge/`, entao emissao e renovacao acontecem sem parar o
proxy. Enquanto o certificado nao existe, o dominio continua sendo servido em
HTTP puro e a CLI avisa - o Nginx nunca sobe apontando para um certificado
inexistente.

Renovacao automatica com systemd:

```bash
sudo cp deploy/reverse-proxy-renew.* /etc/systemd/system/
sudo systemctl enable --now reverse-proxy-renew.timer
```

Ou via cron:

```cron
0 3,15 * * * /usr/local/bin/proxy cert renew >> /var/log/proxy-renew.log 2>&1
```

Para testar o fluxo sem gastar o limite do Let's Encrypt, use `ACME_STAGING=1`.

### Remover

```bash
proxy remove projeto-a
```

Remove a configuracao do Nginx, o registro e, se ninguem mais usar, desconecta o
container da rede `proxy`. O certificado so e apagado se voce pedir
(`--delete-cert`) e se nenhum outro servico usar o dominio.

---

## O que os projetos precisam fazer

Nada de especifico para o proxy. O unico requisito e que o container a ser
publicado esteja rodando e escutando na porta informada.

```yaml
# projeto-a/docker-compose.yml
services:
  frontend:
    image: nginx:stable-alpine
    container_name: projeto-a-frontend
    networks: [internal]

  backend:
    container_name: projeto-a-backend
    networks: [internal]

networks:
  internal:
    name: projeto-a-internal
```

Recomendacoes (nao obrigatorias):

- nao publique portas no host (`ports:`); use `expose:` quando quiser documentar;
- de um `container_name` estavel ao servico que sera publicado;
- mantenha backend e banco somente na rede interna.

Exemplos completos em [examples/](examples/).

---

## Seguranca

- Somente o container do Nginx publica portas no host. As aplicacoes ficam
  acessiveis apenas pela rede Docker.
- Apenas o container publicado entra na rede `proxy`; os demais permanecem
  isolados na rede interna do projeto.
- Requisicoes para dominios nao publicados sao encerradas com `444`, e o
  `default_server` de TLS recusa o handshake (`ssl_reject_handshake`) em vez de
  apresentar o certificado de outro dominio.
- Todo dado de entrada (nome, container, porta, dominio, prefixo, tamanho) passa
  por validacao de lista permitida antes de chegar a um arquivo de configuracao;
  wildcards de dominio sao recusados justamente para nao capturar subdominios que
  ninguem publicou.
- A CLI conversa com o Docker pelo SDK oficial. Os unicos comandos executados sao
  `nginx -t`, `nginx -s reload` e uma sonda TCP, sempre como lista de argumentos,
  nunca por shell - nao ha caminho para command injection.
- Alteracoes so sao aplicadas depois de `nginx -t` passar; em caso de erro a
  configuracao anterior e restaurada e nenhum reload acontece.
- Headers de proxy (`X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`,
  `X-Forwarded-Host`, `X-Forwarded-Port`) sao adicionados em todas as rotas.
  `Upgrade`/`Connection` so sao repassados quando o servico foi publicado com
  `--websocket`.
- `server_tokens off` esconde a versao do Nginx; TLS 1.2/1.3 com ciphers
  modernos.

Um servico interno so vai parar na internet se alguem rodar `proxy add`
explicitamente para ele.

---

## Operacao

**Resiliencia a restart de container.** Os upstreams sao referenciados por
variavel com o resolver do Docker (`127.0.0.11`). Isso significa que:

- o Nginx sobe e recarrega mesmo com o container de destino parado (responde
  502 nas rotas afetadas, o resto do proxy continua no ar);
- quando o container volta, mesmo com IP novo, o trafego volta sozinho, sem
  `proxy reload`.

**Recuperacao.** Se os arquivos em `nginx/sites/` forem perdidos ou editados a
mao, `proxy sync` regenera tudo a partir do registro. Para backup, basta copiar
`data/proxy.db` (e `letsencrypt/`, se quiser preservar os certificados).

**Logs.** Cada dominio tem os proprios arquivos:
`nginx/logs/<dominio>.access.log` e `nginx/logs/<dominio>.error.log`. Para
rotacionar:

```bash
sudo cp deploy/logrotate.conf /etc/logrotate.d/reverse-proxy
```

---

## Problemas comuns

| Sintoma | Causa provavel |
| --- | --- |
| `502 Bad Gateway` | Container parado, porta errada ou aplicacao ouvindo em `127.0.0.1` dentro do container em vez de `0.0.0.0` |
| `nothing is listening on <container>:<porta>` | A aplicacao ainda esta subindo, ou a porta informada nao e a porta interna |
| Conexao encerrada sem resposta | Dominio nao publicado: o `default_server` responde `444` |
| certbot falha | DNS ainda nao aponta para o servidor, ou a porta 80 nao esta aberta para a internet |
| `cannot talk to the Docker daemon` | Usuario fora do grupo `docker` |

---

## Desenvolvimento

Rodar a suite de testes nao exige a imagem da CLI nem Docker - so um venv local
para quem vai mexer no codigo (usuarios finais nao precisam disto, so do
`install.sh`):

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

Os testes cobrem validacao de entrada, geracao de configuracao, persistencia e o
comportamento transacional do apply (rollback quando `nginx -t` falha) sem
precisar de Docker.

Estrutura:

```text
reverse-proxy/
├── docker-compose.yml          # stack do Nginx
├── Dockerfile                  # imagem da CLI (a CLI roda em container, nao no host)
├── install.sh                  # builda a imagem e instala o launcher em /usr/local/bin/proxy
├── nginx/
│   ├── nginx.conf              # config base (resolver, map de upgrade, logs)
│   ├── conf.d/00-default.conf  # default_server que recusa dominios desconhecidos
│   ├── snippets/               # headers de proxy, websocket, TLS, ACME
│   └── sites/                  # gerado pela CLI
├── src/proxy_cli/
│   ├── cli.py                  # comandos e prompts
│   ├── manager.py              # orquestracao (add/remove/sync)
│   ├── nginx.py                # geracao, validacao, reload e rollback
│   ├── templates.py            # renderizacao dos server blocks
│   ├── dockerops.py            # Docker SDK
│   ├── certs.py                # Let's Encrypt, autoassinado, customizado
│   ├── store.py                # registro SQLite
│   └── validators.py           # validacao de toda entrada
├── deploy/                     # timer systemd de renovacao
├── examples/                   # projetos de exemplo
└── tests/
```
