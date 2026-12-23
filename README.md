# Bot de Vendas de Vídeos no Telegram

Bot que vende acesso a um **canal privado de vídeos** e só libera o link de entrada **depois que o pagamento é confirmado**. O pagamento via **Pix é automático** (PushinPay ou Mercado Pago) e o **Telegram Stars** também é automático; quem prefere pode usar Pix manual com confirmação do administrador.

> **Privacidade no Pix:** com a **PushinPay** (recomendado), a cobrança é emitida pela conta de pagamento da plataforma (CNPJ `31.232.970/0001-46`) e o pagador vê a PushinPay, não os dados pessoais do vendedor. Conta Mercado Pago pessoal continua podendo exibir o titular no app do banco.

## Como funciona

1. O cliente envia `/start` e vê o plano, o preço e as formas de pagamento.
2. Escolhe pagar:
   - **Telegram Stars (automático):** o bot envia uma fatura, valida o `pre_checkout_query` e libera na hora em que o Telegram confirma o `successful_payment`.
   - **Pix automático via PushinPay (recomendado):** o bot cria a cobrança Pix pela API da PushinPay, exige a confirmação de que o comprador tem **18 anos ou mais**, envia o QR Code + Pix Copia e Cola (com a PushinPay como processadora) e consulta o status respeitando o limite de **1 consulta por transação a cada minuto** (polling, sem webhook ou servidor público). Quando o status vira `paid`, o acesso é liberado **automaticamente**.
   - **Pix automático via Mercado Pago (alternativo):** o bot cria a cobrança Pix pela API do Mercado Pago, envia o QR Code + Pix Copia e Cola e verifica o pagamento a cada poucos segundos (polling, sem webhook). Quando o status vira `approved`, o acesso é liberado **automaticamente**. Atenção: uma conta pessoal do Mercado Pago pode exibir o nome/CPF do titular no app do banco.
   - **Pix manual (alternativo):** o bot gera o Pix Copia e Cola com a sua chave; o cliente toca em “Já fiz o pagamento” e o administrador recebe botões **Confirmar pagamento** / **Cancelar**. Só depois de confirmar o acesso é liberado.
3. Ao liberar, o bot cria um **link de convite de uso único** para o canal privado, com validade configurável, e envia ao cliente.
4. Quando a assinatura vence (`SUBSCRIPTION_DAYS`), o bot remove o cliente do canal e avisa que o acesso expirou. Com `SUBSCRIPTION_DAYS=0`, o acesso é vitalício e não há remoção.

Garantias de que nada é liberado antes do pagamento:

- Stars: só reage a `successful_payment`, com `pre_checkout_query` validado (pedido pendente, mesmo cliente, mesmo valor).
- Pix automático: só libera quando a API do gateway informa pagamento confirmado (`paid` na PushinPay, `approved` no Mercado Pago) para o pagamento daquele pedido.
- Pix manual: só libera após o administrador confirmar.
- Cada pedido só pode ser marcado como pago uma única vez; pagamentos/confirmações duplicados são ignorados.
- O convite do canal é de uso único, expira e só é gerado para quem tem acesso ativo.
- Pix expirado/cancelado é cancelado no Mercado Pago (quando aplicável) ou encerrado localmente na PushinPay, e o cliente é avisado.

## Requisitos

- Python 3.10+ com `venv` (testado em Python 3.14) **ou** Docker
- Um bot criado no Telegram
- Um canal privado onde os vídeos ficarão publicados
- Para Pix automático: conta na **PushinPay** com token de API (recomendado) **ou** conta no **Mercado Pago** com Access Token de produção
- Para Pix manual: uma chave Pix

## Modo mais rápido: um comando faz quase tudo

```bash
cd telegram-video-bot
./setup.sh
```

O assistente (`setup.py`):

1. Instala as dependências em `.venv`.
2. Valida o token do bot no Telegram.
3. Pede para você enviar `/start` ao bot e adicionar o bot como administrador do canal; ele **detecta automaticamente seu ID de administrador e o ID do canal**.
4. Valida as permissões do bot no canal.
5. Pergunta preço, duração e forma de pagamento (PushinPay, Mercado Pago, Pix manual ou só Stars) e valida o token do gateway escolhido.
6. Salva o `.env` (permissão 600), testa a configuração e **inicia o bot em segundo plano**.

Depois é só enviar `/start` para o bot.

> A única etapa que não dá para automatizar é criar o bot no **@BotFather** (o Telegram exige que seja feito pela sua conta): envie `/newbot`, escolha nome/username e copie o token. O canal privado também precisa ser criado por você. O assistente cuida do resto.

### Controlar o bot em segundo plano

```bash
./status.sh   # mostra se está rodando, o supervisor e as últimas linhas do log
./stop.sh     # para o bot (o serviço 24h aguarda até ./start.sh)
./start.sh    # inicia novamente em segundo plano
tail -f bot.log
```

O `./start.sh` inicia o `supervisor.sh`, que mantém o `bot.py` rodando e o **reinicia automaticamente** se o processo cair (com espera progressiva em caso de falhas repetidas).

### Rodando 24 horas por dia

- **Neste ambiente Termux/Android:** o script `~/vip-bot-service.sh` inicia o bot em um container Ubuntu destacado do terminal/OpenCode, adquire o *wake lock* do Termux e reinicia o container se necessário. O `.bashrc` do Termux chama esse serviço ao abrir o terminal, e `~/.termux/boot/00-vip-bot.sh` está pronto para o **Termux:Boot** (instale o app Termux:Boot pelo F-Droid e abra-o uma vez para ativar o início automático após ligar o celular).
- Para maior estabilidade no celular, desative a otimização de bateria para o **Termux** (bateria sem restrição) e mantenha o aparelho ligado com internet.
- **Em VPS Linux:** use `systemd` ou Docker com `restart: unless-stopped` além do supervisor.

### Hospedagem grátis no GitHub Actions (sem Termux/celular)

O repositório já inclui `.github/workflows/telegram-video-bot.yml`, `ci/github_run.sh` e `ci/github_state.py`. O fluxo roda o bot em blocos de **5h40** (limite do GitHub é 6h por job), mantém um job pendente no grupo de concorrência e salva o SQLite criptografado no branch `bot-state` (chave derivada do `BOT_TOKEN`).

Passos:
1. O repositório precisa ser **público** para minutos ilimitados no Actions (o `.env` nunca é commitado; o banco no branch `bot-state` é criptografado e autenticado).
2. Cadastre um secret principal no GitHub: `BOT_ENV_B64` = conteúdo do arquivo `.env` em base64 (`base64 -w0 .env`). Opcionalmente, cadastre também o secret `PUSHINPAY_TOKEN`; o workflow injeta esse valor no `.env` na execução (substituindo um `PUSHINPAY_TOKEN` que já exista), sem precisar regerar o `BOT_ENV_B64`.
3. Faça commit/push do workflow e da pasta `telegram-video-bot` no branch `main`. Dispare o workflow **Telegram VIP Bot (24h grátis)** uma vez em *Actions* (ou aguarde o agendamento de hora em hora).
4. Pare o serviço do Termux (`./stop.sh`) para não haver duas instâncias usando o mesmo token.

> **Limitações honestas:** GitHub Actions não é uma hospedagem 24/7 tradicional. Podem existir pausas curtas (segundos/minutos) a cada ~6h na troca de job, atrasos ocasionais de fila do GitHub e risco de bloqueio por uso contínuo/fora do propósito de CI. O Telegram reenvia mensagens pendentes, mas Pix/expirações só são processados quando o job está ativo. Para operação comercial sem pausas, prefira VPS com `systemd`/Docker. Não troque o `BOT_TOKEN` sem antes migrar o estado do branch `bot-state` (a criptografia deriva dele).

## Configuração manual (opcional)

Se preferir não usar o assistente:

```bash
cp .env.example .env
# edite o .env
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

Principais variáveis do `.env`:

| Variável | Descrição |
|---|---|
| `BOT_TOKEN` | Token do BotFather (obrigatório) |
| `ADMIN_IDS` | IDs numéricos dos administradores, separados por vírgula (obrigatório) |
| `CHANNEL_ID` | ID numérico do canal privado de vídeos (obrigatório) |
| `BOT_NAME`, `PLAN_NAME`, `DESCRIPTION` | Textos exibidos ao cliente |
| `PRICE_BRL_CENTS` | Preço em centavos para Pix (`2990` = R$ 29,90) |
| `PRICE_STARS` | Preço em Telegram Stars (`0` desativa Stars) |
| `PAYMENT_METHODS` | `stars`, `pix` ou `stars,pix` |
| `SUBSCRIPTION_DAYS` | Duração do acesso em dias; `0` = vitalício |
| `INVITE_TTL_HOURS` | Validade do link de convite (horas) |
| `SUPPORT_CONTACT` | Opcional: `@usuario` ou link no botão “Falar com o vendedor” |
| `PIX_MODE` | `auto` (gateway, liberação automática) ou `manual` (confirmação do admin). Se omitido: `auto` quando há `PUSHINPAY_TOKEN` ou `MERCADOPAGO_ACCESS_TOKEN`, senão `manual` |
| `PIX_PROVIDER` | Gateway do Pix automático: `pushinpay` (recomendado), `mercadopago` ou vazio. Vazio usa PushinPay se `PUSHINPAY_TOKEN` existir; senão Mercado Pago |
| `PUSHINPAY_TOKEN` | Token de API da PushinPay (obrigatório para Pix automático via PushinPay) |
| `PUSHINPAY_BASE_URL` | Opcional: base da API PushinPay (padrão `https://api.pushinpay.com.br`; sandbox: `https://api-sandbox.pushinpay.com.br`) |
| `MERCADOPAGO_ACCESS_TOKEN` | Access Token de produção do Mercado Pago (obrigatório se `PIX_PROVIDER=mercadopago`) |
| `PIX_POLL_SECONDS` | Intervalo do laço de verificação do Pix automático (padrão `5`; na PushinPay cada transação só é consultada a cada `62s` no mínimo) |
| `PIX_EXPIRATION_MINUTES` | Validade do QR Code Pix automático (padrão `30`) |
| `PIX_KEY` | Chave Pix do modo manual (prefira chave aleatória; CPF/telefone/e-mail ficam visíveis no código) |
| `PIX_NAME`, `PIX_CITY` | Opcionais/ignorados: o bot não envia nome nem cidade do titular no BR Code (usa `PIX`/`BRASIL`) |
| `DB_PATH` | Banco SQLite (padrão `data/bot.db`) |
| `EXPIRY_CHECK_SECONDS` | Intervalo de verificação de acessos vencidos (padrão `300`) |

Com Docker: preencha o `.env` e rode `docker compose up -d --build` (o banco fica no volume `./data`).

### Como configurar a PushinPay (recomendado)

1. Crie a conta em [app.pushinpay.com.br/register](https://app.pushinpay.com.br/register) e conclua o KYC (CPF, documento com foto, selfie e comprovante de endereço).
2. Use o produto **Conta Virtual** (não escolha Conta Nominal): nela a cobrança sai pela PushinPay e o pagador vê a PushinPay/PSP no app do banco, não o titular vendedor. A aprovação e a liberação para conteúdo adulto (+18) dependem da análise da PushinPay.
3. No painel, gere um **token de API**. Se o bot roda no GitHub Actions (IPs dinâmicos), **não** ative restrição por IP no token.
4. Coloque o token em `PUSHINPAY_TOKEN` no `.env` (ou cadastre o secret `PUSHINPAY_TOKEN` no GitHub). Com `PIX_MODE=auto` e sem `PIX_PROVIDER`, o bot usa a PushinPay automaticamente. Para fixar: `PIX_PROVIDER=pushinpay`.

Regras da integração já aplicadas no bot:

- `POST /api/pix/cashIn` com valor em centavos, sem `webhook_url` (o bot não tem servidor público) e sem dados pessoais do vendedor na cobrança.
- Consulta `GET /api/transactions/{id}` no máximo **1x a cada 62 segundos por transação** (limite de 1x/minuto da PushinPay para não bloquear a conta). O botão “Já paguei” também respeita essa janela.
- Status tratados: `created`/`pending` = aguardando, `paid` = liberar acesso, `canceled` = encerrar pedido. Não existe status `failed`.
- Antes de gerar o Pix, o cliente precisa confirmar explicitamente que tem **18 anos ou mais**; a confirmação fica registrada no pedido (`age_confirmed`).
- Os Termos de Uso da PushinPay exigem aviso de que ela atua exclusivamente como processadora de pagamentos; o aviso aparece na oferta e nas mensagens do Pix.
- O BR Code tem nome/cidade do titular removidos (campos 59/60 → `PIX`/`BRASIL`) e o QR é gerado localmente a partir do código sanitizado; a imagem base64 da PushinPay nunca é usada.
- A API não oferece cancelamento de cobrança pendente: o botão “Cancelar pedido” encerra o pedido localmente e para de consultá-lo. O limite inicial costuma ser de **R$ 150 por transação Pix**; se a criação falhar, cliente e admin são avisados.
- Verifique no primeiro pagamento real se o app do banco mostra PushinPay/PSP (e não dados pessoais). Se a PushinPay recusar o seu KYC/conteúdo adulto, não use dados falsos: fale com o suporte deles ou use outra solução legítima (por exemplo, Telegram Stars ou conta PJ/CNPJ).

O bot não precisa de webhook: ele consulta o status do pagamento diretamente na API da PushinPay.

### Como obter o Access Token do Mercado Pago (alternativo)

1. Acesse o [Mercado Pago Developers](https://www.mercadopago.com.br/developers/panel/app) com a conta que vai receber os pagamentos.
2. Crie/selecione uma aplicação e abra **Credenciais de produção**.
3. Copie o **Access Token** (começa com `APP_USR-`). Tokens `TEST-` não recebem pagamentos reais.
4. Coloque em `MERCADOPAGO_ACCESS_TOKEN` e defina `PIX_PROVIDER=mercadopago` (ou use `PIX_MODE=auto` sem `PUSHINPAY_TOKEN`).

O bot consulta o status do pagamento diretamente na API do Mercado Pago a cada `PIX_POLL_SECONDS` segundos. A cobrança Pix é criada com expiração e com `external_reference` igual ao número do pedido.

> Para receber Pix automático, a conta do Mercado Pago precisa estar habilitada para receber pagamentos via Pix (conta de vendedor). Se a criação da cobrança falhar, o cliente e os administradores são avisados e nada é liberado.

## Comandos do administrador

Envie no privado do bot (apenas IDs em `ADMIN_IDS`):

| Comando | O que faz |
|---|---|
| `/admin` ou `/stats` | Painel com vendas, acessos ativos, pendências e configuração |
| `/pending` | Lista pedidos Pix aguardando pagamento/confirmação |
| `/confirm <pedido>` | Confirma um Pix manualmente e libera o acesso (também serve de liberação forçada no Pix automático) |
| `/cancel <pedido>` | Cancela um pedido Pix pendente (cancela no Mercado Pago ou encerra localmente na PushinPay) |
| `/grant <user_id> [dias]` | Libera acesso manualmente (sem `dias`, usa o padrão; `0` = vitalício) |
| `/revoke <user_id>` | Revoga o acesso e retira o cliente do canal |
| `/link <user_id>` | Gera e envia um novo link de acesso para quem tem acesso ativo |
| `/refund <pedido>` | Estorna um pagamento em Stars, revoga o acesso e retira do canal |

Comandos para qualquer usuário: `/start`, `/comprar`, `/status`, `/id`, `/pix` (gera um novo Pix).

## Pagamentos

### Telegram Stars

- Meio nativo do Telegram para bens e serviços digitais em bots; não exige gateway externo.
- As Stars ficam na conta do bot e o saque é feito pelo [Fragment](https://fragment.com) conforme as regras do Telegram.
- Estorno pelo bot com `/refund <pedido>`.

### Pix automático via PushinPay

- O bot cria a cobrança Pix via `POST /api/pix/cashIn`, com valor em centavos, descrição do plano e **sem** `webhook_url`.
- Antes de gerar o código, o comprador precisa tocar em **“Confirmo que tenho 18 anos ou mais”**. Sem essa confirmação nenhum Pix é criado.
- O BR Code tem nome/cidade do titular removidos (campos 59/60, trocados por `PIX`/`BRASIL`); o QR Code é gerado localmente a partir do código sanitizado e o Pix Copia e Cola vai em mensagem separada com botão **Copiar código Pix**. A imagem `qr_code_base64` da PushinPay não é usada.
- As mensagens informam que o pagamento é processado pela **PushinPay**, que atua exclusivamente como processadora de pagamentos.
- A verificação de status usa `GET /api/transactions/{id}` com limite rígido de **1 consulta por transação a cada 62 segundos** (claim atômico no SQLite; vale também para o botão “Já paguei”). Status `paid` libera o acesso; `canceled` ou expiração local encerram o pedido e avisam o cliente.
- Como a API não tem endpoint para cancelar cobrança pendente, “Cancelar pedido” encerra localmente e deixa de consultar a transação.
- O bot não expõe nenhum dado pessoal do vendedor na criação da cobrança: o token identifica a conta e o pagador vê a PushinPay/PSP.

### Pix automático via Mercado Pago

- O bot cria o pagamento Pix via `POST /v1/payments`, remove nome/cidade do titular do BR Code (campos 59/60, trocados por `PIX`/`BRASIL`) e envia o QR Code em tamanho compacto (com margem branca) e o Pix Copia e Cola em uma mensagem separada, com botão **Copiar código Pix** (cópia direta para a área de transferência).
- A verificação do pagamento é sempre pelo ID da cobrança no Mercado Pago, então a anonimização do nome/cidade no código não afeta a confirmação automática.
- Observação: o app do banco do pagador ainda pode exibir o nome/CPF mascarado do titular da conta recebedora por exigência do próprio Pix. Para ocultar a identidade do vendedor, use a PushinPay (Conta Virtual), uma conta de empresa (CNPJ com nome fantasia) ou Telegram Stars.
- A cada `PIX_POLL_SECONDS` segundos o bot consulta os pedidos pendentes; em `approved` chama a mesma rotina de liberação (`fulfill_order`).
- Pedido expirado é cancelado no Mercado Pago (`PUT /v1/payments/{id}` com `status: cancelled`) e marcado como expirado.
- O botão “Já paguei (verificar agora)” força uma consulta imediata; “Cancelar pedido” cancela no Mercado Pago antes de encerrar o pedido.
- Se o Pix for aprovado, mas a criação do link do canal falhar, o admin recebe um alerta com `/link <user_id>` para reenviar depois de corrigir a permissão.

### Pix manual

- O bot gera o BR Code (EMV + CRC16) com valor e `txid` do pedido, usando nome/cidade genéricos (`PIX`/`BRASIL`) e sem exibir dados do titular.
- O QR Code e o Pix Copia e Cola são enviados separados, com botão **Copiar código Pix**.
- O administrador recebe o aviso “Cliente avisou que pagou o Pix” e precisa conferir o recebimento antes de clicar em **Confirmar pagamento** (ou usar `/confirm <pedido>`).

## Observações de segurança e operação

- Mantenha o canal **privado** e o bot como administrador com as permissões **Convidar usuários via link** e **Banir usuários**.
- Nunca compartilhe `BOT_TOKEN`, `PUSHINPAY_TOKEN`, `MERCADOPAGO_ACCESS_TOKEN` nem o `.env`.
- Faça backup de `data/bot.db`.
- Rode **apenas uma instância** por token (duas instâncias causam erro 409).
- O link de convite é de uso único; se o cliente perder o link, pode tocar em “Acessar o canal de vídeos” em `/status` ou `/start` para gerar outro enquanto o acesso estiver ativo.
- O bot verifica as permissões no canal ao iniciar e avisa os administradores se algo estiver faltando.
- Para produção, use `./start.sh` (supervisor com auto-reinício), `systemd` ou Docker com `restart: unless-stopped`.
- Em `PIX_MODE=auto`, o gateway configurado (PushinPay ou Mercado Pago) é a fonte da verdade para pagamento; `/confirm` existe apenas como liberação manual de emergência.

## Estrutura

```
telegram-video-bot/
├── bot.py               # fluxo do bot, comandos, callbacks, Pix automático e liberação
├── setup.py             # assistente interativo (detecta admin/canal, valida e inicia)
├── setup.sh             # cria .venv, instala dependências e chama setup.py
├── start.sh / stop.sh / status.sh
├── supervisor.sh        # mantém o bot rodando e reinicia automaticamente se cair
├── ci/github_run.sh     # orquestra execução + estado criptografado no GitHub Actions
├── ci/github_state.py   # snapshot/restauração criptografada (AES-256 + HMAC) do SQLite
├── config.py            # leitura/validação do .env
├── db.py                # SQLite: usuários, pedidos e acessos (com migração automática)
├── pix.py               # geração do BR Code Pix manual (EMV + CRC16) e anonimização
├── pushinpay.py         # cliente da API Pix da PushinPay (cashIn + consulta de transação)
├── mercadopago.py       # cliente da API de pagamentos do Mercado Pago
├── telegram_client.py   # cliente HTTP da Bot API
├── tests/               # 65 testes (Pix, PushinPay, Mercado Pago, banco, fluxos completos)
├── .env.example
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

## Testes

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

Os testes cobrem CRC/BR Code Pix, clientes PushinPay e Mercado Pago (com servidor HTTP falso), detecção de `PIX_MODE`/`PIX_PROVIDER`, limite de 1 consulta/minuto por transação, confirmação 18+, anonimização do BR Code, atomicidade dos pedidos, extensão/expiração de acessos e os fluxos completos de Pix manual, Pix automático (PushinPay e Mercado Pago: aprovação, botão de verificação, cancelamento, expiração e falha na criação) e Stars (pre-checkout, pagamento, duplicidade e estorno) usando APIs falsas.
