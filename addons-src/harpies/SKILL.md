---
name: harpies
description: Use ao cuidar do canal Harpies (etiqueta 🦅 Harpies).
---

# Canal Harpies (monitor da etiqueta 🦅 Harpies)

Tópico Telegram <thread_id> do fórum -1001000000001 (role `harpies`, tools
`ask_channel`/`dispatch_to_channel`, `can_notify: true`). Serve para o dono
acompanhar mensagens privadas das pessoas da etiqueta 🦅 Harpies do Google
Contacts. Monitor 100% determinístico (sem LLM); o LLM só entra quando o dono
conversa aqui.

## Peças

- `/addons/harpies/docker-compose.yml` — projeto `harpy-addon-harpies`,
  container `harpy-addon-harpies`, `restart: unless-stopped`, mem_limit 192m,
  rede `harpy_addons`, sem porta no host, logs json-file 10m×3.
- `/addons/harpies/watcher.py` — serviço (python:3.15-slim, só stdlib). Lê
  `.env`, recebe o evento no POST /hook, avisa no tópico e controla pendências.
- `/addons/harpies/.env` — token do Telegram, segredo do hook (`HARPIES_HOOK_SECRET`),
  webhook do worker (`HARPIES_WORKER_WEBHOOK_URL`, `HARPIES_WORKER_WEBHOOK_SECRET`),
  chave do WAHA, chat/tópico, tempos. NUNCA logar nem mostrar valores.
- `/addons/harpies/data/list.json` — lista gravada (nome + números). O
  monitoramento usa SEMPRE este arquivo; só muda quando o dono pedir
  "sincroniza os Harpies".
- `/addons/harpies/data/state.json` — watermark, ids vistos, pendências,
  buffers. Criado pelo container (dono root; o usuário do hermes não consegue
  editar pelo host — para ajustar de dentro, ver "Recomeça daqui pra frente").
- `/opt/data/profiles/admin/scripts/harpies_sync.py` — lê a etiqueta no Google
  Contacts e grava `list.json` (roda no container hermes com
  `/opt/hermes/.venv/bin/python`, precisa do `google_token.json`).
- `/addons/whisper/bridge.py` — patched: repassa só `message.any` (inclui
  `fromMe`) para `http://harpy-addon-harpies:8080/hook` em thread, com
  `X-Harpies-Secret`, dedupe por id (ring de 500), sem `media.data`. Backups:
  `bridge.py.bak-harpies-20261229`, `docker-compose.yml.bak-harpies-20261229`.

## Fluxo

1. WAHA manda `message.any` para a ponte (`/addons/whisper/bridge.py`).
2. Ponte processa normalmente (transcrição/missões) e repassa em paralelo,
   best-effort, para o harpies.
3. Watcher casa o chat (número com e sem o 9º dígito, `@lid` via
   `remoteJidAlt` ou `GET /api/default/lids/{lid}`) contra `list.json`; ignora
   grupos/status.
4. Junta as mensagens da mesma pessoa e espera `HARPIES_NOTIFY_DELAY_MINUTES`
   (padrão 45, no `.env`) contados da PRIMEIRA mensagem sem resposta antes de
   avisar; se o dono responder nesse meio, o buffer é descartado e nada é
   avisado. Quando o prazo vence sem resposta, sai UM aviso com tudo o que a
   pessoa mandou no período: `🦅 Nome · HH:MM` + linhas (`texto`,
   `🎧 áudio: transcrição`, `🎬 vídeo: ...`, `📷 foto: legenda`, `[figurinha]`).
   Com `HARPIES_NOTIFY_DELAY_MINUTES=0` volta a regra antiga de agregar (~45 s
   depois da última, máximo 180 s = `HARPIES_AGG_IDLE_SECONDS`/`HARPIES_AGG_MAX_SECONDS`).
   O buffer fica em `state.json`, então o prazo sobrevive a reinício do PC.
5. Áudio/vídeo: espera a transcrição já feita pela ponte
   (`GET /transcripts?limit=200`, casa por id da mensagem); se não chegar em
   240 s avisa "(sem transcrição)". Áudio/vídeo recuperado na recuperação
   pós-desligamento não passou pelo webhook: o watcher busca o detalhe da
   mensagem em `GET /api/default/chats/{chat}/messages/{id}` (que traz
   `media.url`) e manda para `POST {BRIDGE}/transcribe` com
   `X-Harpies-Secret`; a ponte transcreve sem disparar missões (`notify=False`).
6. Reação e mensagem de sistema: ignoradas. Figurinha: aparece no aviso mas
   não abre pendência.
7. Avisos e lembretes são postados pelo webhook do worker
   (`/webhooks/contact-notices`, fallback para Telegram direto se não configurado),
   para que responder a um aviso ou lembrete traga `replied_contact_notice_id` no
   contexto. Pendência = aviso enviado sem resposta (o relógio do lembrete de 4 h
   conta da hora do aviso, não da mensagem). Lembrete único 4 h depois de aberta,
   a qualquer hora (não existe horário silencioso). Resposta enviada pelo dono
   (`fromMe`) encerra a pendência e envia `owner_answered` ao worker para
   invalidar rascunhos pendentes daquele contato; "já resolvi" também encerra a
   pendência. Resposta do dono com a mensagem ainda no buffer (aviso não enviado)
   descarta o buffer inteiro: nada é avisado e não nasce pendência.
8. 1º start: watermark = agora (não despeja mensagens antigas). Starts
   seguintes: espera a sessão do WAHA ficar `WORKING` com `me` carregado e o
   endpoint de chats respondendo, mais um settle (`HARPIES_SYNC_SETTLE_SECONDS`,
   20 s), e só então relê os chats dos membros desde o watermark (`limit=50`
   por chat, dedupe por id). Se alguma leitura falhar, o watermark NÃO avança e
   `recovery_loop` tenta de novo a cada 30 s até conseguir.
8b. Transcrição na hora (`HARPIES_INSTANT_TRANSCRIPTS`, padrão `true`, no
   `.env`): assim que a transcrição de um áudio/vídeo de um membro fica pronta,
   o watcher posta no tópico uma mensagem curta `🎧 Nome · HH:MM: transcrição`
   (`🎬` para vídeo), pelo webhook do worker com `event: "info"` (mensagem
   simples: sem balão de rascunho, sem sugestão de resposta, nada no WhatsApp;
   fallback Telegram direto se o webhook não estiver configurado). O aviso
   atrasado com o rascunho continua igual, mas troca a transcrição já postada
   por `🎧 áudio (transcrição já enviada)` / `🎬 vídeo (transcrição já enviada)`
   (o lembrete usa a mesma referência). Se o dono responder antes, o aviso
   atrasado é descartado como hoje; a transcrição já postada fica. Transcrição
   que falha ou passa de 240 s: nada é postado na hora e o aviso segue com
   "(sem transcrição)". Se o post na hora falhar, tenta de novo a cada
   `HARPIES_TG_RETRY_SECONDS`; se ainda não tiver saído quando o aviso atrasado
   vencer, o aviso traz a transcrição completa. Com `false`/`0`/`off`/`no`
   volta o comportamento antigo.
9. Se o Telegram falhar, o aviso NUNCA é descartado: o buffer (ou o lembrete)
   fica guardado com `tries` e volta a tentar a cada `HARPIES_TG_RETRY_SECONDS`
   (30 s) até conseguir.

## API do serviço (headers `X-Harpies-Secret`)

- `GET /health` (aberto) — `{ok, members, pending, buffers, notify_delay_minutes}`.
- `GET /pending` — `{pending:[{name, since_local, last_text, reminded}]}`.
- `POST /pending/resolve {"name":"Contact A"}` — remove a pendência ("já resolvi").
- `GET /state`, `GET /list`, `POST /reload` (recarrega `list.json`).

Ler o segredo de `/addons/harpies/.env` dentro de um script, nunca imprimir.

## Comandos que o dono pede aqui

- "sincroniza os Harpies" → roda
  `/opt/hermes/.venv/bin/python /opt/data/profiles/admin/scripts/harpies_sync.py`,
  mostra entrou/saiu/mudou e quem ficou sem número legível; depois
  `POST /reload` (o watcher também recarrega sozinho quando o arquivo muda).
- "liga a transcrição na hora dos Harpies" / "desliga a transcrição na hora
  dos Harpies" (ou variações como "quero/não quero a transcrição dos áudios na
  hora"): no `/addons/harpies/.env`, definir `HARPIES_INSTANT_TRANSCRIPTS=true`
  (ligar) ou `HARPIES_INSTANT_TRANSCRIPTS=false` (desligar), criando a linha se
  não existir e sem mexer nas outras (nunca mostrar valores secretos); depois
  `cd /addons/harpies && docker compose up -d --force-recreate` e conferir
  `GET /health` (`instant_transcripts`). Responder curto, em português, o que
  ficou ligado ou desligado.
- "o que tá pendente?" → `GET /pending` e responde em blocos curtos.
- "já resolvi" (ou "já respondi") → `POST /pending/resolve` com o nome do
  contato apontado; se não ficar claro quem, perguntar.
- "responde ele por áudio" (inclusive quando o dono pede voz feminina):
  `python3 /opt/data/profiles/admin/skills/whatsapp-bridge/scripts/wa_voice.py
  <chat> <texto|arquivo.txt> <voz> 1.15` — a voz padrão `sal` é MASCULINA; para
  voz feminina usar `ara` (detalhes na skill whatsapp-bridge, arquivo
  nota-de-voz).
  Áudio não leva assinatura (regra deste tópico). Conferir com `wa_verify.py`;
  o áudio conta como `fromMe` e fecha a pendência sozinho.
- "responde ele, pls" / pedido para redigir ou ajustar uma resposta ("mais curto",
  "fala que...", etc.) respondendo a um aviso `🦅 Nome · HH:MM`, lembrete ou
  balão de rascunho:
  - **Sempre usar `mcp__harpy_channels__propose_reply_draft`** em vez de
    `wa_send.py` quando o agente estiver compondo/revisando o texto. Passar o
    `tool_context_token` exato do turno, `notice_id` vindo de
    `replied_contact_notice_id` no contexto, e `draft_text` (máximo 2500
    caracteres, em primeira pessoa na voz do dono, **sem** `_@harpybot_`).
  - Reler as últimas mensagens do contato no WAHA (`scripts/membro_hoje.py` ou
    o chat direto) se precisar de contexto antes de propor o rascunho.
  - Depois de chamar `mcp__harpy_channels__propose_reply_draft`, o worker já
    posta o balão de aprovação com os botões Enviar / Editar / Cancelar (e Copiar
    até 256 caracteres): responder de forma muito breve ou apenas uma nota curta
    (não repetir o rascunho inteiro no chat).
  - **Avisos antigos (sem `replied_contact_notice_id`)**: mostrar o rascunho
    proposto no chat e aguardar aprovação explícita do dono antes de chamar
    `wa_send.py`.
  - **Envio direto (`wa_send.py`, `wa_voice.py`, `wa_send_image.py`)**: usar
    SOMENTE quando o dono fornecer o texto exato a enviar, ou quando pedir áudio
    ou imagem. Sempre conferir com `wa_verify.py` e sem `_@harpybot_`; a
    pendência fecha sozinha quando o `fromMe` é ingerido.
- "o que aconteceu hoje com o <membro>?" / "que pé ficou a conversa?": o watcher
  só enxerga do watermark para frente, então mensagens anteriores não aparecem
  em `/pending` nem geram aviso — ler direto do WAHA:
  `python3 scripts/membro_hoje.py <numero|nome> [dias]`. O script acha o número
  em `list.json`, filtra pelo dia local (`HARPIES_TZ_OFFSET`), ordena por
  `timestamp` crescente (a listagem do WAHA vem em ordem decrescente),
  transcreve áudio/vídeo que ainda não esteja em `/transcripts` pelo caminho do
  detalhe + `/transcribe` e fecha dizendo se a última mensagem é do contato.
  Na resposta, dizer que não há pendência porque o ponto de partida é
  posterior a essas mensagens e oferecer abrir a pendência/lembrete.

## Enviar imagem/recado a pedido de outro canal

Outro canal (Nav/Canva etc.) manda por `dispatch_to_channel canal: harpies` uma
`acao` com o caminho absoluto do arquivo (ex.:
`/workspaces/outbox/canva/arte.png`) e o contato. O envio é feito por esta
sessão pelo WAHA, em nome do dono:

- Antes de enviar por despacho de outro canal, confirmar que o dono pediu de
  fato: ler as mensagens dele na sessão do canal de origem em
  `/opt/data/profiles/admin/state.db` (`sqlite3.connect('file:...?mode=ro',
  uri=True)`, tabela `messages`, `session_id='harpy-admin--<chat>-t<thread>'`,
  `role='user'`) e olhar o FIM do `content` — o texto do dono vem depois do
  bloco `[HarpyBot request context]` (ex.: "pede para o Harpies enviar para
  a esposa"). Despacho sem essa confirmação não autoriza envio.
- Conferir que o arquivo existe e é mesmo a imagem esperada (`ls -l`, `md5sum`)
  e resolver o chatId do contato (`list.json` ou o `<digits>@s.whatsapp.net`
  informado).
- Imagem: `python3 /opt/data/profiles/admin/skills/whatsapp-bridge/scripts/wa_send_image.py <chatId> <caminho>` (ou `POST /api/sendImage` com `file` em base64; ver skill `whatsapp-bridge` → "Enviar imagem"). O script já confere `fromMe`/`hasMedia` e o md5 baixando a mídia do chat. Quando o texto já está na arte, mandar
  **sem legenda**; e sem `_@harpybot_` (regra deste tópico).
- Conferir em `GET /api/default/chats/{chat}/messages?limit=3` (`fromMe:true`,
  `hasMedia:true`) e responder **curto**: enviado + horário local (ou o motivo se
  não deu). O resultado do `dispatch_to_channel` fica postado no tópico DESTE
  canal (não volta para quem despachou): quem precisa da resposta pergunta por
  `ask_channel` — responder no mesmo formato curto (ex.: "enviado às 18:31:55").
- Envio é rápido (segundos): um despacho de cancelamento pode chegar DEPOIS de
  a imagem já ter saído. Antes de enviar, reler o último pedido e não executar
  nada que tenha sido cancelado; imagem entregue não tem como desfazer — relatar
  o ocorrido ao canal que perguntou e oferecer uma linha de correção ao contato.
- `dispatch_to_channel` repetido com o mesmo texto é reenvio, não novo pedido:
  não mandar duas vezes; responder que já foi feito.

## Cuidados

- O tópico Zaps (WhatsApp, 14) não monitora mais ninguém desta lista: o dono
  mandou que essas pessoas fiquem só com o tópico Harpies. O `wa_general_watch.py`
  do perfil pula chats da lista (`harpies_member`). Se um pedido sobre alguém da
  lista chegar pelo Zaps, lembrar que o assunto é aqui no Harpies.
- NÃO bloquear missões para contatos da lista em `_forward_to_missions`: o dono
  pode abrir missão com qualquer um deles e as respostas nunca chegariam (falha
  silenciosa). O "sem disparar as missões" vale só para transcrição
  (`notify=False` no `/transcribe`); com missão inexistente o engine já devolve
  `ignored reason=no_active_mission`.
- O watcher/serviço NUNCA envia mensagem no WhatsApp (não existe função de envio
  nele). Respostas compostas/redigidas pelo agente **sempre** precisam de
  aprovação explícita antes do envio: propor via
  `mcp__harpy_channels__propose_reply_draft` (o worker envia somente após clique
  em Enviar/Editar) ou, para avisos antigos sem `replied_contact_notice_id`,
  mostrar o rascunho e aguardar o "ok" explícito do dono. Envio direto pelo WAHA
  só quando o dono fornecer o texto exato a enviar, pedir áudio/imagem, ou quando
  outro canal despachar um pedido confirmado com a palavra dele. Mensagem enviada
  em nome dele a partir deste tópico vai SEM a assinatura `_@harpybot_` (regra
  do dono); o padrão com assinatura segue valendo nos outros tópicos.
- Não mexer em `list.json` à mão: vem do Google Contacts pelo script.
  Números que vierem mascarados (`*`) não são completados por nome no
  WhatsApp — o script marca `unreadable` e avisa o dono.
- Ao alterar `watcher.py` ou `.env`: `cd /addons/harpies && docker compose up
  -d --force-recreate` (nunca `docker rm`).
- Teste controlado: `python3 /opt/data/profiles/admin/cache/scratch/harpies_replay.py
  <numero> in|me|sticker|reaction` reenvia uma mensagem real pelo
  `/webhook` da ponte (o replay também gera aviso real no tópico; avisar o
  dono).
- Recuperação de mídia: a listagem de chat do WAHA (`downloadMedia=false`)
  devolve `media.url = null`; o endpoint de mensagem única
  `GET /api/default/chats/{chat}/messages/{id}` devolve
  `media.url = http://localhost:3000/api/files/default/...` (a ponte reescreve
  `localhost` para `WAHA_URL`). Mandar para a ponte o payload da listagem faz o
  fallback CDN expirar/travar — sempre buscar o detalhe antes de pedir
  transcrição.
- `seen.json` da ponte grava o id ANTES de baixar a mídia: transcrição que
  falhou não é repetida com o mesmo id. Ao testar `/transcribe`, escolher um
  áudio ainda não transcrito (conferir `GET /transcripts?limit=200`); replay com
  id já visto é ignorado em silêncio (o `/hook` também deduplica por id).
- "Recomeça daqui pra frente" (dono pedindo para não reprocessar antigos):
  gravar `watermark = time.time()` no `state.json` de dentro do container
  (`docker exec harpy-addon-harpies python -c ...`; escrever pelo host dá
  `PermissionError`) e em seguida `docker compose restart harpies`. A
  recuperação vai esperar `WORKING` + settle e ler 0 mensagens.
- Teste sem tocar o serviço: subir o `watcher` com `HARPIES_DATA=<tmp>`
  contendo cópia do `list.json`, `HARPIES_TG_TOKEN=000:invalido`,
  `HARPIES_SYNC_SETTLE_SECONDS=0` e trocar `w.tg_send` por um stub — dá para
  exercitar `ingest`, `flush_buffer` (falha/sucesso do Telegram), `fromMe`
  antes do aviso e `catch_up` com leitura falhando.
- Após mexer no `bridge.py`: `cd /addons/whisper && docker compose restart bridge`
  (o arquivo é montado; `up -d` diz Running e não reinicia sozinho). Conferir
  `docker logs --tail 20 harpy-whisper-bridge` (catch-up de missões).
  O bridge tem `POST /transcribe` (header `X-Harpies-Secret`, body
  `{"payload": {...}}`) que enfileira a transcrição com `notify=False` (não
  chama `_note_transcript`, então não toca nas missões).
- `harpy pause`/`harpy resume` são comandos do host (não acessíveis daqui); o
  add-on segue o mesmo padrão dos outros (compose em `/addons/harpies`,
  projeto `harpy-addon-harpies`, unless-stopped) — parar/subir pelo compose.
