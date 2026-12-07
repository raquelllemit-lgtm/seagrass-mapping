# Deploying SeaMap PH on Render (free plan)

## What you need
- The code on GitHub (private is fine; Render asks permission to read it)
- A Render account (sign up with GitHub)
- Your Google Earth Engine service-account key file (the `.json`) - **do not commit it**

## Steps
1. **Push to GitHub.** The included `.gitignore` already excludes the key, `seagrass.db` and `runs/`.
   Run `git status` before committing and make sure none of them is listed.
2. **Render dashboard -> New -> Web Service**, pick your repo.
3. Settings:
   - Language/Runtime: **Python 3**
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app --workers 1 --threads 4 --timeout 300`
   - Instance type: **Free**
4. **Environment variables** (Environment tab):

   | Name | Value |
   |---|---|
   | `SEAGRASS_SECRET_KEY` | long random text. Make one with `python -c "import secrets; print(secrets.token_hex(32))"` |
   | `GEE_KEY_JSON` | open the key `.json` in a text editor, copy **everything**, paste as the value |
   | `DEMO_EMAIL` | login email for panelists, e.g. `panel@seagrass.demo` |
   | `DEMO_PASSWORD` | a throwaway password (not one you use anywhere else) |
   | `DEMO_USERNAME` | e.g. `panel` |
   | `PYTHON_VERSION` | only if the build fails; e.g. `3.11.9` (use the version you ran locally) |

5. Click **Create Web Service**. When the log says the service is live, open the `https://....onrender.com` link.
6. Share the link + demo email/password with the panelists.

## Free-plan behaviour you must know
- The service **sleeps after 15 minutes without visitors** and takes about a minute to wake up. Open the link a few minutes before the demo.
- The filesystem is **ephemeral**: the user database and saved runs are erased on every restart, redeploy or sleep.
  That is why the demo account is created automatically at startup. Accounts that people sign up themselves disappear.
- A comparison report needs two saved runs, so do both runs in the same sitting.
- Every Classify uses your Earth Engine quota.
- If Classify crashes with an out-of-memory error, the free instance is too small: use a paid instance.
- To keep data permanently: paid instance + persistent disk, then set `SEAGRASS_DATA_DIR` to the disk's mount path.

## Security notes
- Anyone with the link can open the login page. Passwords are stored as unsalted SHA-256 (fine for a demo, not for real users).
- After the defense, delete the Render service and rotate or delete the Earth Engine key
  (Google Cloud Console -> IAM & Admin -> Service Accounts -> Keys).
