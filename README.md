# Kenya grocery price tracker

Scrapes Naivas, Jumia, Carrefour and Quickmart daily and publishes a dashboard.

## Put it online (free, ~5 minutes)
1. Create a new GitHub repo (public is needed for free Pages) and upload everything in this folder,
   including the hidden `.github` folder.
2. Repo > Settings > Pages > Source: "Deploy from a branch", Branch: `main`, Folder: `/docs`.
3. Repo > Actions > "Update prices" > Run workflow. After it finishes (a few minutes), your page is at
   `https://<your-username>.github.io/<repo-name>/`.
4. It then updates itself every morning at 07:00 Kenya time.

## Optional phone alerts
Install the ntfy app, subscribe to a hard-to-guess topic name, then add it in
Repo > Settings > Secrets and variables > Actions > New secret, named `NTFY_TOPIC`.

## Tuning
- Edit WATCHLIST (items, target prices) and SITES (URLs) at the top of `grocery_monitor.py`.
- Check a page locally: `python grocery_monitor.py probe "<url>"` (add `render` for Carrefour/Quickmart).
- The dashboard's coloured store chips show if a store returned 0 products and needs fixing.

Note: the repo and prices.db are public. GitHub's servers are outside Kenya, so a store may show
different prices or block them; the store chips will reveal that.
