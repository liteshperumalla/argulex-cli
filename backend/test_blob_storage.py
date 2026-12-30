import io
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import UUID

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from backend.blob_storage import (
    _configuration, _require_local, delete_pdf, retrieve_pdf, save_pdf,
)
from backend.document_intelligence import MAX_BYTES
from backend.main import app

ID = UUID("12345678-1234-1234-1234-1234567890ab")
ENV = {"AZURE_KEY_VAULT_URL":"", "ARGULEX_KEY_VAULT_SECRETS":"",
       "AZURE_STORAGE_ACCOUNT_URL":"https://argulextest.blob.core.windows.net",
       "AZURE_STORAGE_CONTAINER":"argulex-public-pilot"}


def pdf():
    writer=PdfWriter()
    writer.add_blank_page(width=100,height=100)
    buffer=io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@contextmanager
def container_with(blob):
    container=MagicMock()
    container.get_blob_client.return_value=blob
    yield container
    container.get_blob_client.assert_called_once_with("pilot/"+ID.hex+".pdf")


class BlobTests(TestCase):
    def test_opt_in_upload_only_uses_generated_name(self):
        blob=MagicMock()
        data=pdf()
        with patch("backend.blob_storage._container",side_effect=lambda:container_with(blob)), patch("backend.blob_storage._content_settings",return_value="settings"), patch("backend.blob_storage.uuid4",return_value=ID):
            result=save_pdf(data)
        self.assertEqual(result,{"document_id":str(ID),"page_count":1,"bytes":len(data)})
        blob.upload_blob.assert_called_once_with(data,overwrite=False,content_settings="settings",metadata={"page_count":"1"},max_concurrency=1)

    def test_invalid_pdf_no_storage_access(self):
        with patch("backend.blob_storage._container") as container:
            for data in (b"bad",b"x"*(MAX_BYTES+1)):
                with self.assertRaises(HTTPException):
                    save_pdf(data)
            container.assert_not_called()

    def test_download_bounded_and_delete_explicit_id(self):
        blob=MagicMock()
        data=pdf()
        blob.get_blob_properties.return_value=SimpleNamespace(size=len(data))
        blob.download_blob.return_value.readall.return_value=data
        with patch("backend.blob_storage._container",side_effect=lambda:container_with(blob)):
            self.assertEqual(retrieve_pdf(ID),data)
            delete_pdf(ID)
        blob.download_blob.assert_called_once_with(offset=0,length=len(data),max_concurrency=1)
        blob.delete_blob.assert_called_once_with()

    def test_large_archive_not_downloaded(self):
        blob=MagicMock()
        blob.get_blob_properties.return_value=SimpleNamespace(size=MAX_BYTES+1)
        with patch("backend.blob_storage._container",side_effect=lambda:container_with(blob)):
            with self.assertRaises(HTTPException) as err:
                retrieve_pdf(ID)
        self.assertEqual(err.exception.status_code,413)
        blob.download_blob.assert_not_called()

    def test_url_and_container_are_restricted(self):
        with patch.dict(os.environ,ENV):
            self.assertEqual(_configuration(),(ENV["AZURE_STORAGE_ACCOUNT_URL"],ENV["AZURE_STORAGE_CONTAINER"]))
        for update in (
            {"AZURE_STORAGE_ACCOUNT_URL":"https://test.blob.core.windows.net@example.invalid"},
            {"AZURE_STORAGE_ACCOUNT_URL":"https://test.blob.core.windows.net?sig=example"},
            {"AZURE_STORAGE_CONTAINER":"public"},
        ):
            with patch.dict(os.environ,{**ENV,**update}):
                with self.assertRaises(HTTPException):
                    _configuration()

    def test_local_only(self):
        for host in ("203.0.113.10","testclient"):
            with self.assertRaises(HTTPException) as error:
                _require_local(SimpleNamespace(client=SimpleNamespace(host=host)))
            self.assertEqual(error.exception.status_code,403)
        _require_local(SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))

    def test_api_requires_consent_and_validate_id_for_delete(self):
        with patch.dict(os.environ,ENV), patch("backend.blob_storage._require_local"), patch("backend.blob_storage.save_pdf") as save, patch("backend.blob_storage.delete_pdf") as delete, TestClient(app) as client:
            self.assertEqual(client.post("/documents/archive",content=pdf(),headers={"Content-Type":"application/pdf"}).status_code,422)
            self.assertEqual(client.post("/documents/archive?consent=true",content=b"x").status_code,415)
            self.assertEqual(client.delete(f"/documents/archive/{ID}").status_code,422)
            self.assertEqual(client.delete("/documents/archive/not-a-uuid?confirm=true").status_code,422)
            save.assert_not_called()
            delete.assert_not_called()

    def test_api_upload_download_and_delete(self):
        data=pdf()
        with patch.dict(os.environ,ENV),patch("backend.blob_storage._require_local"),patch("backend.blob_storage.save_pdf",return_value={"document_id":str(ID)}) as save,patch("backend.blob_storage.retrieve_pdf",return_value=data),patch("backend.blob_storage.delete_pdf") as delete,TestClient(app) as client:
            result=client.post("/documents/archive?consent=true",content=data,headers={"Content-Type":"application/pdf"})
            self.assertEqual(result.status_code,201)
            save.assert_called_once_with(data)
            result=client.get(f"/documents/archive/{ID}")
            self.assertEqual(result.content,data)
            self.assertIn("attachment",result.headers["Content-Disposition"])
            self.assertEqual(result.headers["Cache-Control"],"no-store")
            self.assertEqual(client.delete(f"/documents/archive/{ID}?confirm=true").status_code,204)
            delete.assert_called_once_with(ID)
            self.assertIn("Private pilot archive",client.get("/documents").text)
