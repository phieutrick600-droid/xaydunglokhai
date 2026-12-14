import firebase_admin
from firebase_admin import credentials
import os

def initialize_firebase():
    if not firebase_admin._apps:
        credential_path = os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )

        if not credential_path:
            raise RuntimeError(
                "Chưa cấu hình Firebase Service Account"
            )

        cred = credentials.Certificate(credential_path)

        firebase_admin.initialize_app(cred)

    return firebase_admin.get_app()