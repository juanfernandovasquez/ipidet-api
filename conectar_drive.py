"""Conecta la plataforma con el Google Drive de IPIDET (una sola vez). Lo corre una persona del equipo en su computadora.

Pasos:
1. En https://console.cloud.google.com (con la cuenta de IPIDET): crear un proyecto, activar «Google Drive API» y, en
   «Credenciales», crear un «ID de cliente de OAuth» de tipo «App de escritorio». Si ipidet.org es Google Workspace,
   en la pantalla de consentimiento elegir «Interno» (así el permiso no caduca). Descargar el JSON del cliente.
2. Correr:   python conectar_drive.py ruta/al/cliente.json
   Se abre el navegador: entra TÚ con la cuenta cuyo Drive se usará (recomendado: administracion@) y acepta.
   El permiso es solo «archivos que crea esta app» (drive.file): la plataforma no ve el resto del Drive.
3. El script muestra tres valores. Cópialos a Render → Environment (y a tu .env si pruebas en local):
   GOOGLE_DRIVE_CLIENT_ID, GOOGLE_DRIVE_CLIENT_SECRET, GOOGLE_DRIVE_REFRESH_TOKEN
   No los pegues en el chat, en el código ni en un commit.
"""
import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

from webapp.drive import SCOPES


def main(ruta: str) -> None:
    flow = InstalledAppFlow.from_client_secrets_file(ruta, SCOPES)
    cred = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    cliente = json.load(open(ruta, encoding="utf-8"))
    datos = cliente.get("installed") or cliente.get("web") or {}
    print("\nCopia estos tres valores en Render → Environment (no los compartas):\n")
    print(f"GOOGLE_DRIVE_CLIENT_ID={datos.get('client_id')}")
    print(f"GOOGLE_DRIVE_CLIENT_SECRET={datos.get('client_secret')}")
    print(f"GOOGLE_DRIVE_REFRESH_TOKEN={cred.refresh_token}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1])
