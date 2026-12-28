Hasiya Top Up Store

Files: app.py, requirements.txt, Procfile, README_DEPLOY.txt
Deploy as a NEW app. Do not replace the ShadowX dashboard or share its database.

Environment variables:
  ADMIN_USER, ADMIN_PASS
  UCBOT_TOKEN, SHELL_USERNAME, SHELL_PASSWORD, SHELL_AUTOCODE
  DB_PATH        a file on persistent storage, e.g. /data/store.db
  Optional: SECRET_KEY, UCBOT_SHELL_CODE (lksgshell), UCBOT_TOPUP_BASE

After deploy: log in as admin, press "Check API", save the auto backup link, press "Send backup now".
Keep the backup channel private (it holds accounts and balances).
Restore overwrites balances and order status with the values in the file. Use the newest backup.
