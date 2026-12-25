# Admin Agent

Agente LAN-only para administrar os containers Docker do stack de mídia pelo
Homepage. Ele **não** lê o `docker-compose.yml`, o `.env` nem arquivos de
configuração dos serviços.

## Escopo

- Lista os containers do projeto Compose `media` e mostra estado, health,
  uptime, imagem e portas.
- Ações permitidas: `start`, `stop`, `restart` e o **deploy do app Aldebaran**
  (via SSH restrito a um único script no host).
- **Ferramentas da Casa**: leitura/escrita da política de quem pode usar as ferramentas de PC/Qwen no app (GET/PUT /admin/tools-policy).
- **Wake-on-LAN do PC**: disparo imediato (POST /admin/wake) e agenda (/admin/wake/schedules) chamada no gaming-agent pela LAN.
- Serviços protegidos: `admin-agent`, `docker-socket-proxy` e `autoheal`.
- Sem `exec`, imagens, volumes, redes, compose ou `.env`.
- Acesso somente pela LAN, com senha dedicada e auditoria.

## Segurança

- O único componente com `/var/run/docker.sock` é o `docker-socket-proxy`.
- O proxy fica em uma rede Docker interna (`admin-internal`), sem porta
  publicada e sem acesso dos demais containers do stack.
- O proxy libera apenas `CONTAINERS`, `POST`, `ALLOW_START`, `ALLOW_STOP` e
  `ALLOW_RESTARTS`; todo o resto é negado.
- O `admin-agent` escuta em `<LAN_IP>:8093` (porta publicada só no IP da
  LAN), valida a rede de origem, a origem CORS e a senha.
- A senha fica em `<ADMIN_PASSWORD_PATH>` (600, fora do
  git) e é montada em `/run/secrets/admin_password`; é lida a cada request, então
  trocar o arquivo não exige restart.
- Após 5 falhas de senha por minuto, o IP fica bloqueado por 1 minuto.
- Toda ação e falha de autenticação vai para `state/admin-audit.jsonl`.
- O deploy do Aldebaran usa uma chave SSH separada, com
  `restrict,command=".../deploy-request.sh"` no `authorized_keys` do host. A
  chave só executa esse script; não abre shell, não encaminha portas e não
  aceita comandos arbitrários. O corpo do request só aceita
  `{"confirm": "deploy"}`.

O proxy permite `GET /containers/*` (incluindo inspect) porque a API do Docker
não separa "listar" de "inspecionar" nessa imagem. Por isso ele só existe na
rede interna, compartilhada apenas com o `admin-agent`. Nunca publique a porta
`2375`.

## Arquivos no Pi

```
<CONFIG_ROOT>/admin-agent/
├── admin_agent.py
├── Dockerfile
└── state/
    └── admin-audit.jsonl

$HOME/.config/admin-agent/
└── password             # 600, montado em /run/secrets/admin_password
```

## Configuração

Variáveis principais (já definidas no compose versionado):

| Variável | Padrão | Uso |
|---|---|---|
| `LISTEN_PORT` | `8093` | porta do agente |
| `ADMIN_ALLOWED_NETWORKS` | `127.0.0.0/8,::1/128,<LAN_SUBNET>` | redes que podem acessar |
| `ADMIN_ALLOWED_ORIGINS` | `http://<LAN_IP>:3000,...` | origens CORS do Homepage |
| `ADMIN_PASSWORD_FILE` | `/run/secrets/admin_password` | senha dedicada (mount externo) |
| `ADMIN_PASSWORD_PATH` | `<ADMIN_PASSWORD_PATH>` | caminho da senha no host (compose) |
| `DOCKER_URL` | `http://docker-socket-proxy:2375` | proxy interno |
| `COMPOSE_PROJECT` | `media` | projeto Compose gerenciado |
| `AUDIT_FILE` | `/state/admin-audit.jsonl` | auditoria |
| `ADMIN_DEPLOY_KEY_PATH` | `<ADMIN_DEPLOY_KEY_PATH>` | chave privada do deploy no host (compose) |
| `DEPLOY_SSH_TARGET` | `wagner@<LAN_IP>` | destino do SSH restrito |
| `DEPLOY_SSH_KEY` | `/run/secrets/deploy_key` | chave privada montada |
| `DEPLOY_KNOWN_HOSTS` | `/app/known_hosts` | host key pinado |
| `DEPLOY_STATUS_FILE` | `/state/aldebaran-deploy.json` | status da última ação |
| `DEPLOY_LOG_FILE` | `/state/aldebaran-deploy.log` | log da última ação |
| `DEPLOY_REQUEST_FILE` | `/state/aldebaran-deploy-request.json` | pedido (ação + notas) gravado antes do SSH |
| `GAMING_URL` | `http://<LAN_IP>:8100` | gaming-agent usado no WOL |
| `WAKE_SCHEDULE_FILE` | `/state/wake-schedules.json` | agenda de wake persistida |
| `WAKE_SCHEDULER_ENABLED` | `1` | liga/desliga o agendador de wake |
| `WAKE_SCHEDULER_TICK_SECONDS` | `20` | intervalo do tick do agendador |
| `WAKE_SCHEDULER_MAX` | `32` | máximo de agendas salvas |
| `TOOLS_POLICY_FILE` | `/tools-policy/tools_policy.json` | política das Ferramentas da Casa (montada de `<CONFIG_ROOT>/tools-policy`) |

Se o Homepage for acessado por outro hostname da LAN, inclua a origem em
`ADMIN_ALLOWED_ORIGINS` (ex.: `http://<LAN_HOSTNAME>:3000`). Em modo remoto/Tailscale a
aba Admin fica oculta, por decisão de escopo.

## Gerar a senha

```sh
mkdir -p $HOME/.config/admin-agent
chmod 700 $HOME/.config/admin-agent
printf '%s' "$(openssl rand -base64 24)" > <ADMIN_PASSWORD_PATH>
chmod 600 <ADMIN_PASSWORD_PATH>
mkdir -p <CONFIG_ROOT>/admin-agent/state
chown <PUID>:<PGID> <CONFIG_ROOT>/admin-agent/state
```

O caminho do host é montado pelo compose via `ADMIN_PASSWORD_PATH`. O motivo de
não deixar a senha em `<CONFIG_ROOT>` é que esse filesystem (fuseblk) não
respeita `chmod 600`.

Para trocar depois, basta reescrever o arquivo; não precisa reiniciar.

## Subir

```sh
cd <STACK_ROOT>
docker compose up -d --build docker-socket-proxy admin-agent
docker compose ps docker-socket-proxy admin-agent
docker logs --tail 50 admin-agent
```

## Testar

```sh
PASS="$(cat <ADMIN_PASSWORD_PATH>)"
curl -s http://<LAN_IP>:8093/health
curl -s -H "X-Admin-Password: $PASS" http://<LAN_IP>:8093/admin/services | python3 -m json.tool
curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Admin-Password: errada' http://<LAN_IP>:8093/admin/services
```

Reiniciar um serviço de teste (FlareSolverr costuma ser seguro):

```sh
curl -s -X POST \
  -H "X-Admin-Password: $PASS" \
  -H 'Content-Type: application/json' \
  -d '{"confirm":"solvearr"}' \
  http://<LAN_IP>:8093/admin/services/solvearr/restart
```

Auditoria:

```sh
curl -s -H "X-Admin-Password: $PASS" 'http://<LAN_IP>:8093/admin/audit?limit=20' | python3 -m json.tool
```

## Deploy do Aldebaran

O deploy é executado no host pelo script
`/home/wagner/PersonalProjects/AldebaranApp/scripts/deploy-request.sh`, que:

- **Atualizar git**: fetch/pull/ff/rebase, sem buildar;
- **Build no GitHub e lançar**: bump/commit/tag no Pi, build assinado no
  GitHub Actions, download do APK e publicação no Update Server usando as notas
  do build como changelog;
- grava status/log em
  `<CONFIG_ROOT>/admin-agent/state/aldebaran-deploy.json` e `.log`.

O `admin-agent` não executa o deploy; ele grava o pedido
(`{"action": "...", "notes": "...", "bump": true}`) em
`<CONFIG_ROOT>/admin-agent/state/aldebaran-deploy-request.json` e chama o host
por SSH com uma chave restrita. Com `bump`, se a versão atual já estiver
publicada, o host incrementa o patch e o `versionCode`, commita
`release: X.Y.Z`, faz push da branch/tag e o GitHub Actions builda o APK; o Pi
baixa e publica. O host precisa do `gh` autenticado. Configure uma vez:

```sh
# chave dedicada (sem passphrase)
ssh-keygen -t ed25519 -f ~/.ssh/aldebaran-deploy -N '' -C 'admin-agent@aldebaran'

# command= obrigatório: a chave só roda o deploy-request.sh
cat ~/.ssh/aldebaran-deploy.pub
# adicione em ~/.ssh/authorized_keys:
# restrict,command="/home/wagner/PersonalProjects/AldebaranApp/scripts/deploy-request.sh" ssh-ed25519 AAAA...

install -m 0600 ~/.ssh/aldebaran-deploy ~/.config/admin-agent/deploy_key
ssh-keyscan -H <LAN_IP> > <CONFIG_ROOT>/admin-agent/known_hosts
chmod 644 <CONFIG_ROOT>/admin-agent/known_hosts
```

No `.env`:

```dotenv
ADMIN_DEPLOY_KEY_PATH=/home/wagner/.config/admin-agent/deploy_key
```

Teste a API:

```sh
curl -s -H "X-Admin-Password: $PASS" \
  'http://<LAN_IP>:8093/admin/deploy?lines=20' | python3 -m json.tool

# só atualiza o git local
curl -s -X POST \
  -H "X-Admin-Password: $PASS" \
  -H 'Content-Type: application/json' \
  -d '{"confirm":"update"}' \
  http://<LAN_IP>:8093/admin/deploy/update | python3 -m json.tool

# build + publicação, com notas customizadas (uma por linha) e bump/push
curl -s -X POST \
  -H "X-Admin-Password: $PASS" \
  -H 'Content-Type: application/json' \
  -d '{"confirm":"deploy","notes":"Corrige o card de administrador\nMelhora o cache das abas","bump":true,"push":true}' \
  http://<LAN_IP>:8093/admin/deploy | python3 -m json.tool
```

O guia completo, incluindo os botões no Homepage e a explicação de segurança,
está em `AldebaranApp/DEPLOY_BACKEND.md`.

## Ferramentas da Casa (política de acesso)

As "Ferramentas da Casa" do app (desligar o PC, cancelar, iniciar/parar o
Qwen) são liberadas por conta: **admin sempre pode**; os demais só se o Id do
usuário Jellyfin estiver na lista `allowed` da política. O arquivo é
`<CONFIG_ROOT>/tools-policy/tools_policy.json` (montado em
`/tools-policy/tools_policy.json` no media-bff e no admin-agent), no formato:

```json
{"allowed": ["<Jellyfin user Id>", "..."]}
```

O BFF lê o arquivo a cada request (mudar a lista não exige restart). O
admin-agent expõe a mesma política para a aba Admin do Homepage:

| Rota | Uso |
|---|---|
| `GET /admin/tools-policy` | lista atual `{"allowed": [...]}` |
| `PUT /admin/tools-policy` | grava `{"allowed": [...]}`; ids validados com `[A-Za-z0-9._@-]{1,128}` |

A lista de usuários candidatos (Id + nome + `isAdmin`) vem do media-agent
(`GET /tools/users`, proxy de `GET /Users` do Jellyfin), chamada direto pela
aba Admin.

## Agendamento de wake (PC da casa)

| Rota | Uso |
|---|---|
| `GET /admin/wake/schedules` | agendas salvas |
| `GET /admin/wake/status` | último wake (manual ou agenda) e resultado |
| `POST /admin/wake` | WOL imediato (`{"confirm": "wake"}`) via `GAMING_URL` |
| `POST /admin/wake/schedules` | cria `{"label", "time": "07:30", "days": [0-6], "enabled"}` (0=Segunda) |
| `POST /admin/wake/schedules/{id}` | edita (campos opcionais) |
| `POST /admin/wake/schedules/{id}/run` | dispara uma agenda manualmente |
| `DELETE /admin/wake/schedules/{id}` | remove |

As agendas ficam em `WAKE_SCHEDULE_FILE` (montado em
`<CONFIG_ROOT>/admin-agent/state`). Com `WAKE_SCHEDULER_ENABLED=1`, um tick
a cada `WAKE_SCHEDULER_TICK_SECONDS` verifica as agendas habilitadas e chama
o `POST /wake` do gaming-agent, que já tem MAC/IP do PC. Toda ação entra na
auditoria.

## Desenvolvimento

```sh
python3 -m py_compile admin_agent.py
python3 -m unittest test_admin_agent -v
```

## Rollback

```sh
cd <STACK_ROOT>
docker compose stop admin-agent docker-socket-proxy
docker compose rm -f admin-agent docker-socket-proxy
# restaurar o docker-compose.yml.bak.<timestamp> se necessário
```
