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
