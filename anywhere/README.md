# JARVIS Anywhere

JARVIS Anywhere connects Android Chrome to the existing Windows Jarvis. Choose the private Tailscale setup below to run the relay on the laptop and keep its task history in the Windows-protected vault. The optional Cloud Run setup uses Firebase Authentication and stores its task queue in Firestore.

## Pair Android with this laptop over Tailscale

1. Open Tailscale on Windows and Android. Sign in to the same tailnet and enable the Android connection.
2. Open **Anywhere** in the JARVIS Ultimate interface. If the HTTPS name is missing, use **Open Tailscale HTTPS settings** and enable HTTPS certificates for the tailnet.
3. Select **Share Jarvis on my tailnet**. Keep JARVIS open while the checklist checks the local relay and private sharing.
4. Select **Start pairing**, scan the QR code on Android, and tap **Request pairing**. Check the account shown on the laptop before approving it.
5. For an internet test, turn off Wi-Fi on the phone, leave mobile data and Tailscale enabled, and send **Check my laptop status**. A completed reply with current laptop measurements verifies this round trip. A QR code or a green checklist alone verifies only a setup step.

## Run on this laptop first

On Windows, `.\tools\start_anywhere.ps1 -Check` checks that the relay can load using the project's dependency folder. Run `.\tools\start_anywhere.ps1` to start JARVIS with the same dependencies. If needed, pass `-Python` followed by the full path to your JARVIS Python executable.

From the Jarvis project directory, use the same Python installation as Jarvis. FastAPI, Uvicorn, requests and pywin32 are already listed in the existing requirements. Stop any running Jarvis instance before testing.

```powershell
Set-Location E:\Jarvis_Upgraded
python tools\run_tests.py tests/test_anywhere.py tests/test_anywhere_pairing.py tests/test_anywhere_private.py -q
python -m anywhere local-relay
```

Leave the relay running. Open a second PowerShell window in the same directory and run:

```powershell
python -m anywhere pair --server http://127.0.0.1:8765 --local --name 'Test laptop'
```

Enter the enrollment secret displayed by the local relay. Open the private link printed by the pairing command **on this laptop**. Sign in with the local demo token, select **Request pairing**, then type `approve` in the second terminal after checking the account. Start Jarvis normally or run `python main.py`. In the web app, send `Check my laptop status`. The task should progress from queued to running to completed, with CPU and RAM readings. The loopback relay uses synthetic identity and in-memory data. To finish, close Jarvis, run `python -m anywhere disconnect`, then stop the local relay. This test does not open a public port or verify Firebase.

## Deploy the optional Cloud Run relay

Use a **dedicated Firebase/Google Cloud project** for this private relay. This step requires your project, billing approval and a signed-in Google Cloud account. No service account key file is needed.

1. In [Firebase Console](https://console.firebase.google.com/), enable Email/Password Authentication, create your own strong-password user, copy its Firebase UID, and create a Firestore database in Native mode. Use Firestore production rules and choose a region that meets your data needs. Register a Web app and save its public JSON configuration as a local file outside the repository. The deploy script uses only `projectId` and `apiKey`. [Firebase Auth REST reference](https://firebase.google.com/docs/reference/rest/auth/)
2. Install the Google Cloud CLI, run `gcloud auth login`, and confirm the active project. Enable the Cloud Run, Cloud Build, Artifact Registry, Secret Manager and Identity Toolkit APIs in that project. Configure the build identity and deployer permissions for a source deployment. Create a separate Cloud Run runtime service account with `roles/datastore.user`, a project custom role containing `firebaseauth.users.get` and `firebaseauth.users.update`, and `roles/secretmanager.secretAccessor` on **only** the enrollment secret below. The deployer needs `iam.serviceAccounts.actAs` on the runtime identity. [Cloud Run source deployment](https://docs.cloud.google.com/run/docs/deploying-source-code) · [Firebase IAM permissions](https://docs.cloud.google.com/iam/docs/roles-permissions/firebaseauth)
3. In Secret Manager, create `jarvis-enroll-secret`, version 1, using a password manager to generate at least 32 random characters. Keep the value in the password manager. Add a billing alert for the project. For a publicly advertised hostname, put rate limits in front of the service and disable direct ingress to the default URL. [Cloud Run secret configuration](https://docs.cloud.google.com/run/docs/configuring/services/secrets)
4. From the project root, preview the deployment with `-WhatIf`, then remove that flag when you want to deploy. Replace the values in quotes with your project details.

```powershell
$deployment = @{
  Project = 'your-project-id'
  Region = 'your-cloud-run-region'
  RuntimeAccount = 'jarvis-relay@your-project-id.iam.gserviceaccount.com'
  FirebaseWebConfig = 'C:\path\to\firebase-web.json'
  AllowedUid = 'your-firebase-user-uid'
}
.\anywhere\deploy.ps1 @deployment -WhatIf
.\anywhere\deploy.ps1 @deployment
```

The public Cloud Run URL serves the phone app. Task routes verify the Firebase ID token, its revocation status, and the configured UID. Device routes accept only the paired laptop credential. The source upload includes only relay code and web assets. If you use the Firebase CLI on this **dedicated** project, `firebase deploy --only firestore --project your-project-id --config .\anywhere\firebase.json` applies the included deny-all client rules and index exemptions. The admin service accesses Firestore through IAM. Do not apply these files to a shared Firestore database with existing rules. [Firebase token verification and revocation](https://firebase.google.com/docs/auth/admin/manage-sessions)

## Pair Android

```powershell
python -m anywhere pair --server 'https://YOUR-CLOUD-RUN-URL' --name 'My laptop'
```

Enter the enrollment secret in the password prompt. Open the five-minute private pairing link in Android Chrome, sign in and choose **Request pairing**. Check the displayed Firebase account on the laptop and type `approve`. If the terminal was closed after enrollment, use `python -m anywhere approve` before the link expires. Start or restart Jarvis. In Android Chrome, choose **Install app** or **Add to Home screen** if offered. Try `Check my laptop status` over mobile data while the laptop is on. Then try `Open Notepad` and review the exact action before approving it on the phone.

Voice input uses the browser's speech recognition for one utterance on demand. Chrome can use its own recognition service. Review or edit the transcript, then tap **Ask** or **Run command**. Text input works on browsers that do not offer speech recognition. Notifications can report completed tasks while the app is open and its refresh loop is running. Closing the app ends polling and forgets the sign-in token. There is no background audio capture or closed-app push service.

## Remote permissions

Type or dictate a question in the phone app and tap **Ask**. Your paired laptop sends that question to its configured AI provider and returns the answer in the phone history. For a follow-up, select an earlier question under **Question context**. JARVIS includes that question and its answer from this laptop. **New question** starts fresh. For requests such as opening Notepad or reading laptop status, tap **Run command**.

| Request | What Jarvis does |
| --- | --- |
| Check my laptop status | Uses Jarvis's system status tool and returns CPU, RAM and desktop availability. The device selector also tracks recent heartbeats. |
| Open Notepad or Calculator | Requires phone approval and an unlocked laptop. Uses fixed Windows executable paths and verifies the foreground app. |
| Find my Physics PDF | Searches names through the existing Jarvis file index, scoped to locally approved folders. Only relative paths are returned. |
| Project status my project | Checks an approved folder and reports results from its existing `junit.xml`, when present. The report timestamp shows how recent it is. |
| Summarize project notes | Requires approval and uses an approved UTF-8 `.txt` or `.md` file up to 16,000 characters. Its text goes to your existing model provider. The phone receives the summary. |

Allow a specific source on the laptop and restart Jarvis after changing permissions:

```powershell
python -m anywhere allow search_roots 'study' 'C:\Users\YOURNAME\Documents\Study'
python -m anywhere allow projects 'my project' 'C:\Work\MyProject'
python -m anywhere allow documents 'project notes' 'C:\Work\MyProject\notes.md'
python -m anywhere show
python -m anywhere remove documents 'project notes'
```

The mobile allowlist excludes arbitrary tests and programs, IDE workspace launch, browser automation, file writes, message or email sending, and learned-skill execution. Those operations remain in the local app. A mobile request passes through Jarvis's bounded intent interpretation and task engine. A valid result comes from the existing Tool Runtime or an approved read, never from a model claiming an action happened.

## Reliability, privacy and recovery

- Queued requests expire after ten minutes. The phone can cancel tasks before execution. Once a task is running, cancellation can no longer guarantee that Windows did nothing. A lost execution lease is marked outcome uncertain and never requeued. The protected laptop outbox can retry result delivery without repeating the task.
- The laptop shows offline after twenty seconds without a heartbeat. Windows lock or unavailable interactive sessions prevent app launches. Sleep, shutdown and loss of internet stop processing until the device reconnects. The feature uses Windows DPAPI for laptop credentials and outbox data, and the relay stores token hashes. It does not store Windows passwords.
- Commands, approved plans and results are stored in Firestore history. History is capped at 60 records per laptop, with terminal entries pruned on later submissions. Retention is not a scheduled purge. Avoid putting secrets in your commands. For stricter retention, delete unneeded device records in your dedicated Firestore project after revocation. Relay activity logs contain identifiers and status, not command text.
- To handle a lost phone, sign in on a trusted device and use **Settings → Sign out all phones** within five minutes of signing in. Revoke the laptop as well to cancel pending commands and disable its credential. Inspect any task already running before repeating it. Change the Firebase password if it may be known to someone else.
- To rotate a laptop credential, close Jarvis, run `python -m anywhere rotate`, then start Jarvis. Credentials expire after 90 days unless rotated. If the rotation response is lost, rerun the same command. If the profile expired or was revoked, disconnect and pair again.
- Roll back locally by closing Jarvis and running `python -m anywhere disconnect`. Revoke it from the phone to invalidate the server credential. The optional code remains dormant with no profile. For source rollback, verify `backups\pre-anywhere-20261118\manifest.json` with `Get-FileHash -Algorithm SHA256`, then restore the matching original files if you have made no later edits to them. The checkpoint excludes live keys, history and saved settings. Leave the new source files in place or remove them after reviewing the manifest and your workspace.
- To roll back a deployed relay, set traffic back to the last known working Cloud Run revision. To disable remote access completely, revoke devices and remove the Cloud Run service in your dedicated project after reviewing retention needs.

## Verification scope

The test suite uses synthetic identities and shared transactional queue logic, tests late or lost results, and includes a mobile Chromium round trip to a loopback relay. It includes real read-only laptop metrics. Local tests cannot prove that Android microphone recognition or the deployed Firebase and Cloud Run combination works in your account. The last step is a live mobile-data test after setup.
