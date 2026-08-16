# OAuth setup (YouTube Data API v3)

This tool uses a **Desktop OAuth client** and stores a refresh token on disk.

## 1. Google Cloud project

1. Open [Google Cloud Console](https://console.cloud.google.com/).
2. Create or select a project.
3. Enable **YouTube Data API v3**.

## 2. OAuth consent screen

1. **APIs & Services → OAuth consent screen**.
2. User type: **External** (or Internal for Workspace).
3. Add your Google account under **Test users** while the app is in Testing.
4. Scopes used at runtime:
   - `https://www.googleapis.com/auth/youtube.upload`
   - `https://www.googleapis.com/auth/youtube.readonly`
   - `https://www.googleapis.com/auth/youtube.force-ssl` (optional; title edits)

## 3. Desktop credentials

1. **APIs & Services → Credentials → Create credentials → OAuth client ID**.
2. Application type: **Desktop app**.
3. Download the JSON.

## 4. Install secrets for this tool

```bash
cp examples/client_secrets.json.example ./client_secrets.json
# paste your client_id / client_secret into client_secrets.json
```

Never commit `client_secrets.json` or `token.json`.

## 5. Authenticate

```bash
ytbulk auth
# or force a fresh browser consent:
ytbulk auth --force

# verify a specific channel id is reachable:
ytbulk auth --expect-channel UCxxxxxxxx
```

A browser opens. Sign in as the **channel owner** (or Brand Account).  
Token is written to `./token.json` (mode `600` when possible).

### Multiple channels

Use a **separate token file per channel**:

```bash
ytbulk --token token_channel_a.json auth --expect-channel UCaaa
ytbulk --token token_channel_b.json auth --expect-channel UCbbb
```

Uploads go to the Google/Brand account selected during consent.

## 6. Quotas

Default project limits (order of magnitude):

| Bucket | Typical default |
|--------|-----------------|
| `videos.insert` | ~100 uploads / day |
| Other methods | 10,000 units / day |

This CLI does **not** pre-cap uploads. It pushes until the API returns a quota/rate-limit error, then sleeps **12 hours** (configurable) and continues.

Request more quota: [YouTube API audit form](https://support.google.com/youtube/contact/yt_api_form).
