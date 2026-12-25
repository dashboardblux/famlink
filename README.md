# FAM Link

FAM Link is a small service that runs on **your own Railway account** with **your own Webull keys**. It follows the trades of the budgets you picked in FAMFOLIO and places them in your account.

- Nobody else ever sees your keys: not the desk, not FAMFOLIO.
- FAMFOLIO can only make your Link do less. It can pause you or drop a budget. It can never raise your limits or switch you to LIVE.
- Every trade the Link receives is signed. The Link checks each signature against the public key you paste in, and refuses anything that doesn't match.
- Your exits keep working even if FAMFOLIO goes down:
  - After a LIVE buy fills, the Link places a protective **stop at Webull**.
  - Anything expiring today is closed by the Link at **15:50 ET**.

FAMFOLIO is free, carries no guarantees, and options can go to zero. You choose your size and can stop at any time.

## Setup (about 5 minutes)

1. In the **FAMFOLIO app → Your Link**, tap **Set up my Link**. Railway opens. Sign up (Continue with Google is quickest) and pick the **Hobby** plan ($5/month, billed to you). The free plan puts services to sleep, which doesn't work for a Link.
2. Tap **Deploy**. There is nothing to type: the FAMFOLIO server, the feed's public key, PAPER mode, the safe limits and the `/data` volume are already filled in. Wait about 2 minutes until it says **Online**.
3. Tap your Link's address (it ends in `.up.railway.app`). On your Link's page tap **Connect to my FAMFOLIO**, pick a **STOP PIN**, and you're done. The app makes your Link token and hands it to your Link; nothing to copy or paste.

Your Link starts in **PAPER**: trades fill at the desk's own prices and no money moves. Its page shows **PAPER** and **FEED OK**.

<details><summary>Connect by hand instead (advanced)</summary>

In the app, open "Connect by hand", tap **Make Link token**, and add these on Railway → your service → Variables: `FAMLINK_TOKEN` (the token), `FAMLINK_PANEL_KEY` (a STOP password), and if missing `FAMLINK_SERVER` and `FAMLINK_PUBKEY` (shown in the app). Optional limits: `FAMLINK_MAX_CONTRACTS` (1), `FAMLINK_MAX_ORDER_USD` (200), `FAMLINK_DAILY_LOSS_USD` (100), `FAMLINK_MAX_OPEN` (2). Keep **Replicas at 1**.
</details>

## Going LIVE (only after your paper week)

1. **Webull:** apply for OpenAPI access (API management). Once approved, make an **App Key** and **App Secret**.
2. **Your Link's page → Go LIVE:** paste the App Key, the App Secret and your STOP PIN, then tap **Save my keys**. They are kept only on your Link's `/data` volume (owner-only), never on FAMFOLIO and never with the desk.
3. **Webull app:** approve the API login it asks for, then refresh your Link's page. It says **Webull approved**.
4. Tick *I understand real money will trade* and tap **Go LIVE**. Your limits still apply. **Back to PAPER** is one tap (with your PIN), and switching only happens when nothing is open.

(Setting `WEBULL_APP_KEY`, `WEBULL_APP_SECRET`, `WEBULL_ENV=production` and `FAMLINK_MODE=LIVE` on Railway by hand still works.)

## Stopping

- **On your Link's page:** enter your STOP PIN and press **STOP**. You can also tick *also sell open positions*. New trades stop at once.
- **On Railway:** set `FAMLINK_STOP=1`. Exits still run.
- **To stop everything:** remove the service on Railway.
