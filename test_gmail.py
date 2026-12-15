
import os.path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly"
]

creds = None

if os.path.exists("token.json"):
    creds = Credentials.from_authorized_user_file(
        "token.json", SCOPES
    )

if not creds or not creds.valid:
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        flow = InstalledAppFlow.from_client_secrets_file(
            "credentials/credentials.json",
            SCOPES
        )
        creds = flow.run_local_server(port=0)

    with open("token.json", "w") as token:
        token.write(creds.to_json())

service = build("gmail", "v1", credentials=creds)

profile = service.users().getProfile(
    userId="me"
).execute()

print("Connected to:", profile["emailAddress"])

results = service.users().messages().list(
    userId="me",
    maxResults=10,
    labelIds=["INBOX"]
).execute()

messages = results.get("messages", [])

print(f"\nFound {len(messages)} inbox messages:\n")

for message in messages:
    data = service.users().messages().get(
        userId="me",
        id=message["id"],
        format="metadata",
        metadataHeaders=["Subject", "From", "Date"]
    ).execute()

    headers = {
        h["name"]: h["value"]
        for h in data["payload"].get("headers", [])
    }

    print("From:", headers.get("From"))
    print("Subject:", headers.get("Subject"))
    print("Date:", headers.get("Date"))
    print("-" * 50)
