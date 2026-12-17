EAMS Cloud Dashboard - Updated Files

Folder contents:
- eams_dashboard.py : Updated Streamlit application
- requirements.txt : Python dependencies
- packages.txt : Linux system packages for Streamlit Community Cloud

Deployment:
1. Extract this folder.
2. Copy all three files into the root of your GitHub repository.
3. Make sure Streamlit Community Cloud is configured to run eams_dashboard.py.
4. Commit and push the files to GitHub.

PowerShell commands (run inside your project folder):
  git add eams_dashboard.py requirements.txt packages.txt
  git commit -m "Update EAMS cloud requester workflow"
  git push origin main

Note: EAMS requester-form field matching and access from Streamlit Cloud still need a live test. The actual EAMS form labels were not verified from a screenshot, and EAMS may restrict automated/cloud access.


TROUBLESHOOTING UPDATE
- Chromium launch now uses container-safe flags (--no-sandbox, --disable-dev-shm-usage, etc.).
- EAMS requester navigation has up to 3 attempts and a 90-second navigation timeout.
- Browser disconnects and cleanup errors are recorded in Streamlit run notes.
- If the browser still exits, check Streamlit Cloud logs for memory/OOM or Chromium dependency errors.
- This does not bypass EAMS access controls, CAPTCHA, authentication, or IP restrictions.
