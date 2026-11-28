# FAM Link

FAM Link is a small service that runs on **your own Railway account** with **your own Webull keys**. It follows the trades of the budgets you picked in FAMFOLIO and places them in your account.

- Nobody else ever sees your keys: not the desk, not FAMFOLIO.
- FAMFOLIO can only make your Link do less. It can pause you or drop a budget. It can never raise your limits or switch you to LIVE.
- Every trade the Link receives is signed. The Link checks each signature against the public key you paste in, and refuses anything that doesn't match.
- Your exits keep working even if FAMFOLIO goes down:
  - After a LIVE buy fills, the Link places a protective **stop at Webull**.
  - Anything expiring today is closed by the Link at **15:50 ET**.

FAMFOLIO is free, carries no guarantees, and options can go to zero. You choose your size and can stop at any time.

## Setup (about 15 minutes)

1. **Railway:** create an account and pick the **Hobby** plan ($5/month). The free plan puts services to sleep, which doesn't work for a Link.
2. **Deploy:** New Project → Deploy from GitHub → choose the FAM Link repo the desk shares with you. Then open the service's Settings:
   - Add a **Volume** mounted at `/data`. This is where the Link remembers what it holds.
   - Keep **Replicas at 1**. Two copies would place every trade twice.
   - Under Networking, click **Generate Domain** to get your Link's page.
3. **FAMFOLIO app → Settings → Link:** tap **Make Link token**. It's shown only once. Copy it along with the **public key**.
4. **Railway → your service → Variables:** add these.

   | Variable | Value |
   |---|---|
   | `FAMLINK_SERVER` | the FAMFOLIO server address the desk gives you |
   | `FAMLINK_TOKEN` | the Link token from step 3 |
   | `FAMLINK_PUBKEY` | the public key from step 3 |
   | `FAMLINK_PANEL_KEY` | a password you choose, for the STOP button on your Link's page |
   | `FAMLINK_MODE` | `PAPER` to start (the default) |
   | `FAMLINK_MAX_CONTRACTS` | contracts per trade (default 1) |
   | `FAMLINK_MAX_ORDER_USD` | dollars per trade (default 200) |
   | `FAMLINK_DAILY_LOSS_USD` | no new trades once you've lost this much today (default 100) |
   | `FAMLINK_MAX_OPEN` | positions open at once (default 2) |

5. Open your Link's page. You should see **PAPER** and **FEED OK**. In PAPER mode, trades fill at the desk's own prices and no money moves.

## Going LIVE (only after your paper week)

1. **Webull:** apply for OpenAPI access, then create an **App Key** and **App Secret** and turn on 2FA.
   - To rehearse first, use Webull's **sandbox** keys (paper money at Webull) and leave `WEBULL_ENV` unset.
2. **Railway Variables:** add these.
   - `WEBULL_APP_KEY` and `WEBULL_APP_SECRET`
   - `WEBULL_ENV=production` (only when you want your real account)
   - `FAMLINK_MODE=LIVE`
3. The first time the Link connects, Webull asks you to **approve the API login in the Webull app**. Approve it.
   - The approval is kept on your `/data` volume, so restarts and redeploys don't ask again. Webull may still ask now and then when the approval expires, and the Link can't trade until you approve.

## Stopping

- **On your Link's page:** enter your panel key and press **STOP**. You can also tick *also sell open positions*. New trades stop at once.
- **On Railway:** set `FAMLINK_STOP=1`. Exits still run.
- **To stop everything:** remove the service on Railway.
