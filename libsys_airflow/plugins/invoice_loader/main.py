from airflow.plugins_manager import AirflowPlugin

from libsys_airflow.plugins.invoice_loader.invoice_loader_view import app

invoice_loader_app = {
    "app": app,
    "url_prefix": "/invoice_loader",
    "name": "Invoice Loader",
}

invoice_loader_view = {
    "name": "Invoice Loader",
    "category": "FOLIO",
    "href": "/invoice_loader/",
}


class InvoiceLoaderPlugin(AirflowPlugin):
    name = "Invoice Loader"
    fastapi_apps = [invoice_loader_app]
    external_views = [invoice_loader_view]
