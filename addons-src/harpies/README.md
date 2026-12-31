# harpies — monitor dos contatos da etiqueta 🦅 Harpies

Serviço determinístico (sem LLM) que recebe os eventos `message.any` repassados
pela ponte `/addons/whisper` e envia os avisos e lembretes para o tópico <thread_id>
do grupo <chat_id> via webhook do worker (`/webhooks/contact-notices`, com
fallback direto para o Telegram se a URL do webhook não estiver configurada).
Transcrições na hora usam `event: "info"` no mesmo webhook (post simples, sem
balão de rascunho).
Quando o dono responde no WhatsApp (`fromMe`), dispara `owner_answered` para
invalidar rascunhos pendentes daquele contato no worker.

- `watcher.py` — serviço (python:3.15-slim, stdlib).
- `docker-compose.yml` — projeto `harpy-addon-harpies`, rede `harpy_addons`.
- `.env` — segredos e ajustes (token do Telegram, `HARPIES_HOOK_SECRET`,
  `HARPIES_WORKER_WEBHOOK_URL`, `HARPIES_WORKER_WEBHOOK_SECRET`, `HARPIES_INSTANT_TRANSCRIPTS`
  (padrão `true`: transcrição de áudio/vídeo postada na hora, sem rascunho),
  tempos; nunca em log).
- `data/list.json` — lista gravada do Google Contacts (nome + números).
- `data/state.json` — watermark, ids vistos, pendências, buffers.
- Script de sincronização: `/opt/data/profiles/admin/scripts/harpies_sync.py`.
- Documentação completa: skill `harpies` do perfil admin.

Endpoints (header `X-Harpies-Secret`): `/health`, `/pending`,
`/pending/resolve` (POST `{"name": "..."}`), `/state`, `/list`, `/reload`,
`/hook` (POST, usado pela ponte).

Subir/recriar: `cd /addons/harpies && docker compose up -d --force-recreate`.
