# Claude connector: forwarded emails into Notion

Claude can file emails that were forwarded to this agent's Gmail inbox: attachments go to Google Drive and are
linked on the Notion page. It signs in with OAuth, so no API key leaves the server, and it works from anywhere
Claude does.

It can only see and file mail that matches `PPMCP_GMAIL__LABEL_QUERY` (mail your Gmail filters labeled for
filing). Everything else in the API still needs `PPMCP_API_KEY`, and the connector's tokens don't open it.

## Turn it on

1. Add two lines to the `.env` the container reads (no quotes):

   ```env
   PPMCP_CONNECTOR__PUBLIC_URL=https://agent.example.com
   PPMCP_CONNECTOR__PASSWORD=a long password you haven't used elsewhere
   ```

   The address must be the public `https` one, and the password at least 12 characters. If either is missing, the
   connector stays off.
2. Update the container to the new image, so it's recreated with the new settings.
3. Check it. The first must print your address ending in `/mcp`; the second must print `401`:

   ```bash
   curl https://agent.example.com/.well-known/oauth-protected-resource/mcp
   curl -s -o /dev/null -w "%{http_code}" -X POST https://agent.example.com/mcp
   ```

4. In Claude, add a custom connector with the URL `https://agent.example.com/mcp`. If it asks for a sign-in method,
   choose OAuth with automatic registration (DCR) and leave the client ID and secret empty. Press **Connect**, type the
   connector password, and press **Allow**.

## Tools

| Tool | What it does |
|---|---|
| `list_forwarded_emails` | Reads: forwarded emails waiting to be filed, with their attachment names |
| `file_forwarded_emails` | Writes: saves the attachments in Drive, creates the Notion page with links, marks the email processed |
| `get_filing_status` | Reads: the result of a filing that was still working |

`file_forwarded_emails` takes `email_ids` from the list (up to 5). It waits up to 50 seconds, because Cloudflare ends
a request after about 100, and then answers `"status": "working"` with a `job_id` for `get_filing_status`. Asking
twice for the same email returns the same job instead of filing it again. Each email comes back with `notion_pages`,
`attachments`, `problems` and `safe_to_archive_original`.

## Notes

- **Disconnect:** change `PPMCP_CONNECTOR__PASSWORD` and recreate the container. Every connection ends.
- Sign-ins are kept as hashes in `connector.db` next to the Gmail token (`PPMCP_CONNECTOR__STATE_PATH` overrides it).
  If that file is lost, connect again.
- Access lasts an hour and renews itself; after 90 days without use, sign in again.
- Five wrong passwords from one address lock it out for 15 minutes.
- Only Claude's own return address, or a program on your own computer, can receive a sign-in. Allow another with
  `PPMCP_CONNECTOR__REDIRECT_URIS=["https://..."]`.
- If Claude can't reach the server, look in Cloudflare under **Security → Events** and skip bot checks for `/mcp`,
  `/oauth/` and `/.well-known/`.
