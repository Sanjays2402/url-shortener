# minify — Serverless URL Shortener

A fully serverless URL shortener on AWS: paste a long URL into a single-page
frontend, get a short link back — optionally with your own custom alias and
an expiry — and every visit is a 302 redirect with an atomic click counter
and last-clicked timestamp. No servers, no containers, no maintenance.

## Architecture

![Architecture](docs/architecture.svg)

## How it works

1. **Shorten** — `POST /shorten` with `{"url": "..."}` (plus optional
   `"alias"`, `"expiresIn"` seconds, and `"maxClicks"` budget). The handler validates the URL (must be
   absolute `http(s)`, ≤ 2048 chars) and, when supplied, the alias (3–32 chars
   of letters/digits/`-`/`_`, reserved words like `shorten`/`api` blocked) and
   the expiry (60 s … 365 days). It mints a cryptographically random 7-char id
   — or claims your alias — and writes it to DynamoDB with
   `ConditionExpression="attribute_not_exists(shortId)"` so id collisions can
   never overwrite an existing link; a taken alias returns `409`. An
   `expiresAt` epoch attribute arms DynamoDB TTL so the link self-deletes.
   Returns `{"shortId", "shortUrl"}` (plus `expiresAt`/`maxClicks` when set).
   A link with a click budget stops resolving once the budget is spent.
2. **Redirect** — `GET /{id}` runs a single conditional `UpdateItem` that
   verifies the id exists and is not expired *and* atomically increments
   `clickCount` (`if_not_exists(clickCount, 0) + 1`) while stamping
   `lastClickedAt`, then returns a `302` (with `Cache-Control: no-store`, so repeat visits
   still count and expiry still bites) with the target in the `Location`
   header. Unknown or expired ids get a `404` (expiry is enforced at read
   time, since DynamoDB's TTL sweeper can lag). Link-preview crawlers
   (Slack, Discord, Twitter, and friends) and `HEAD` requests still get
   the redirect but do not count as clicks. Query parameters on the
   short link (UTM tags and the like) are forwarded onto the target,
   unless the target already carries that parameter.
3. **Stats** — `GET /stats/{id}` returns read-only click statistics for a link:
   `targetUrl`, `clickCount`, `createdAt`, `lastClickedAt` (null until the first
   click), and `expiresAt` when the link has an expiry. It is a plain DynamoDB
   `get_item` — it never increments the counter — and it 404s unknown or
   expired ids, just like the redirect handler. The literal `/stats/{id}` route
   takes precedence over `/{id}`, which is why `stats` is a reserved alias.
   Example: `curl -s "$API/stats/aB3xK9q"`.
4. **Delete** — creating a link returns a one-time `deleteToken` (only its
   SHA-256 hash is stored). `DELETE /{id}` with an `X-Delete-Token` header
   removes the link; without the token it returns `403`, so knowing a
   short id is not enough to delete someone else's link.
5. **Health** — `GET /health` returns `{"status": "ok", ...}` without
   touching DynamoDB, for uptime checks and post-deploy smoke tests.
6. **Frontend** — static files in `frontend/` served from an S3 website bucket.
   The app calls the API's `/shorten` endpoint (set `API_BASE` in `app.js` after
   deploying), offers optional custom-alias and expiry-picker controls, a
   copy-to-clipboard button, and keeps a small recent-links history in
   `localStorage`. Each new link includes a QR code generated in your browser
   from the returned short URL, including any stage prefix and custom alias.
   Select **Download PNG** to save it as `qr-<shortId>.png`.
7. **Throttling** — the HTTP API's default route settings cap traffic at
   10 req/s with a burst of 20, with detailed metrics enabled, so the public
   `/shorten` endpoint can't be abused into a DynamoDB bill.

Full endpoint, field, and error reference: [docs/api.md](docs/api.md).

## Deploy

Prerequisites: AWS CLI configured with credentials, plus the
[SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).

```bash
cd url-shortener

# 1. Build and deploy the backend (guided on first run — accept the defaults)
sam build
sam deploy --guided

# 2. Note the ApiEndpoint output, e.g.
#    https://abc123.execute-api.us-east-1.amazonaws.com

# 3. Point the frontend at the API, then upload all four files, including qr.js
#    (edit frontend/app.js and set API_BASE to the ApiEndpoint)
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name <your-stack-name> \
  --query "Stacks[0].Outputs[?OutputKey=='FrontendBucketName'].OutputValue" \
  --output text)
aws s3 sync frontend/ "s3://$BUCKET/" --delete
```

Tear down with `sam delete` when you're done experimenting.

## Free-tier cost notes

Everything here sits comfortably inside the AWS Free Tier for a portfolio
project:

| Service | Free tier (monthly) | This project |
|---|---|---|
| Lambda | 1M requests + 400k GB-seconds | 128 MB / 10 s functions, tiny usage |
| API Gateway (HTTP) | 1M API calls | a few calls per demo |
| DynamoDB | 25 GB storage, 25 WCU/RCU | on-demand, a few KB of links |
| S3 | 5 GB storage, 20k GETs | four small static files |

Beyond the free tier, cost is effectively pay-per-use pennies.

## Testing

```bash
# unit tests (mocked DynamoDB, no AWS credentials needed;
# frontend tests also need Node on PATH)
pip install -r requirements-dev.txt
python -m pytest tests/ -v

# compile and syntax checks
python -m py_compile src/*/app.py
node --check frontend/app.js
node --check frontend/qr.js

# validate the SAM template before deploying
sam validate --lint
```

CI (`.github/workflows/ci.yml`) runs the pytest suite, a compile check on
every handler, a frontend syntax check, plus `sam validate`
on every push to `main` and every PR.

End-to-end after deploying:

```bash
API="https://<api-id>.execute-api.<region>.amazonaws.com"

# create a link (custom alias + 7-day expiry shown as options)
curl -s -X POST "$API/shorten" \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/some/long/path", "alias": "my-link", "expiresIn": 604800}'

# follow it (expect a 302 to the target)
curl -s -o /dev/null -w "%{http_code} -> %{redirect_url}\n" "$API/<shortId>"
```

## Enhancement ideas

- [x] **QR codes** — scan a new short link or download its QR code as a PNG.
- **Auth** — Cognito authorizer so only you can create links (redirects stay public).

## Terms & Disclaimer

By using this project you agree to the following.

- **No warranty.** This software is provided "as is", without warranty of any kind, express or implied, including merchantability, fitness for a particular purpose, and non-infringement.
- **No liability.** To the maximum extent permitted by law, the author and contributors are not liable for any claim, loss, or damage (direct, indirect, incidental, or consequential, including lost data or profits) arising from its use.
- **Your responsibility.** You use it at your own risk and are responsible for complying with the laws that apply to you.
- **Your data.** Keep backups; data loss is possible. If you process other people's personal information, you are responsible for complying with privacy laws such as US state privacy laws (e.g. CCPA), PIPEDA and Quebec's Law 25 (Canada), and the Digital Personal Data Protection Act, 2023 (India).
- **Cloud costs and security.** If you deploy this, you are responsible for its security configuration and for any charges from your cloud provider.
- **Third parties.** Names, logos, APIs, and services of others belong to their owners and are used for identification only; no affiliation or endorsement is implied.
- **Your statutory rights.** Nothing here limits rights that cannot be waived by agreement, including under consumer-protection laws in the USA, Canada (including Quebec), and India (Consumer Protection Act, 2019).
- **License.** Released under the [MIT License](LICENSE).

## Content, Assets & Fair Use

- **Original work.** Unless noted otherwise (including below), the code, text, design, and images in this repository were created by the author.
- **Libraries, fonts, and icons.** Third-party libraries, fonts (for example Google Fonts), and icon sets belong to their creators and are used under their own licenses; see the dependency manifests and each source for terms.
- **Logos, brands, and screenshots.** Third-party names, logos, and screenshots appear only to identify or describe their products (nominative use). They remain the property of their owners and do not imply affiliation or endorsement.
- **Ideas and inspiration.** Where this project is inspired by another product, game, or idea, it is an independent implementation. It borrows only general ideas, mechanics, or styles, which are not anyone's exclusive property, and is meant to contain no third-party code or artwork used without permission.
- **Fair use and fair dealing.** Any third-party material is used in limited ways for purposes such as education, research, review, commentary, or identification, relying on fair use in the USA (17 U.S.C. § 107), fair dealing in Canada (Copyright Act, ss. 29–29.2), and fair dealing in India (Copyright Act, 1957, s. 52), where they apply.
- **Concerns and takedown requests.** If you own rights in something here and believe it is used improperly, [open an issue](https://github.com/Sanjays2402/url-shortener/issues) or contact the author through their GitHub profile with a link to the material and your claim. It will be reviewed promptly and credited, changed, or removed as appropriate. You may also use GitHub's DMCA process.
- **Contributions.** By contributing, you confirm you have the right to submit your contribution and agree it is licensed under this repository's license.
