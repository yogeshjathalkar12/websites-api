# Raptor mail gateway (free): lets the server send through a customer's own mailbox

The server runs on a free host that blocks the mail ports, so it could not send through a customer's Gmail / Microsoft / Zoho mailbox (that is why web mail
went through the desktop app). A free Cloudflare Worker can open mail connections (not port 25), so the server asks this Worker to do the SMTP
conversation. Everything else (daily limits, sending hours, opt-outs, unsubscribe links, tracking) stays on the server.

Cost: nothing. Cloudflare Workers Free; one email = one small request.
Tested: the Worker's code against a real local mail server (`node --test cloudflare/mail-gateway/worker.test.mjs`, 11 tests) and the server side with
stand-in answers (`tests/test_mail_gateway.py`). NOT tried on Cloudflare's network with a real mailbox yet: that is step 3 below.

## 1. Put the Worker on Cloudflare (5 minutes)
1. Cloudflare dashboard > Workers & Pages > Create > **Create Worker** > name it `raptor-mail-gateway` > Deploy (the Hello World one).
2. **Edit code** > select everything > paste the whole of `worker.js` > **Deploy**.
3. Settings > Variables and Secrets > **Add** > Type **Secret**, name `GATEWAY_SECRET`, value = a long random string. Make one with
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Keep it; the server needs the same value. Save and deploy.
4. Note the Worker's address, like `https://raptor-mail-gateway.<your-account>.workers.dev`.

## 2. The 10-minute test: can this Worker reach a mail server? (sends nothing, needs no password)
In PowerShell:
```powershell
$secret = Read-Host "Gateway secret"
Invoke-RestMethod -Method Post -Uri "https://raptor-mail-gateway.<your-account>.workers.dev/probe" -Headers @{ "X-Gateway-Secret" = $secret } -ContentType "application/json" -Body '{"host":"smtp.gmail.com","port":587,"security":"starttls"}'
```
- `ok : True` and "Connected to smtp.gmail.com:587": the free plan works. Go on.
- `ok : False`, `stage : connect`: Cloudflare refused the connection from the free plan. Stop and tell me; the next free option is different (see below).

## 3. Switch the server over
Render > your service > Environment: add `MAIL_GATEWAY_URL` (the Worker address, no trailing slash) and `MAIL_GATEWAY_SECRET` (the same secret). Save (it redeploys).
Nothing else changes: `smtp_enabled()` is now true, so the web app offers "Connect your own mailbox" and the server sends through the Worker.
Try it with your own mailbox: web app > Email automation > connect a Gmail account with an app password > a campaign to yourself > Send now.

## What the server still needs from you
- The scheduler: the server only sends when something calls its `/tick` (the website repo's `raptor-tick` workflow, every 10 minutes, once the
  repository variable `RAPTOR_TICK` is `on`). Without it only "Send now" (3 emails per click) sends.
- The server's `AUTOMATION_CRON_SECRET` and the database parts of the email feature, as before.

## Safety
- Every call needs `X-Gateway-Secret`; wrong or missing = 401. Ports other than 465, 587, 2525 are refused, and so are IP addresses and `localhost`
  as host names. At most 5 recipients and 3 MB per call.
- The mailbox password is in the request body over HTTPS and in the Worker's memory for one call. The Worker stores and logs nothing. Never add
  `console.log` of a request.
- The customer's password is stored encrypted on the Raptor server for this mode (as the older web design did), not on Cloudflare. That is a change from
  "the password never leaves your PC"; the desktop app's own mailbox is unaffected.

## If the free Worker cannot do it
Other free ways, each with a catch: send over Gmail's / Microsoft's web APIs (needs the OAuth apps and, for reading replies on Gmail, a paid security
review); a free VM that allows mail ports (Oracle Always Free: asks for a card to sign up); keep using the desktop relay.

## Files on mail (attachments)

Campaigns written in the web app can carry files when they are sent through this gateway (the server builds the whole message, files included, and this Worker only
moves it). Because a **free** Cloudflare Worker may use only a few milliseconds of CPU, and a message with a file is megabytes of text, the server allows
**600 KB of files in all per email** by default. Larger sends are refused with a plain message (the email is never sent without its files). On a paid Worker you
can raise it: set `MAIL_GATEWAY_MAX_FILE_KB` on the server (never above 2048; the Worker takes at most 3 MB of request). If a Worker runs out of CPU, the server
sees a gateway that does not answer properly and the campaign waits and tries again later. `prepareData` in `worker.js` was made cheaper for this; paste the new
`worker.js` into Cloudflare to get it (it works the same either way for mail without files).
