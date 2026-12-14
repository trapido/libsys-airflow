from airflow.plugins_manager import AirflowPlugin

from libsys_airflow.plugins.invoice_loader_approvals.apps.invoice_loader_approvals_view import (
    app,
)

invoice_loader_approvals_app = {
    "app": app,
    "url_prefix": "/invoice_loader_approvals",
    "name": "Invoice Loader (Approvals)",
}

invoice_loader_approvals_view = {
    "name": "Invoice Loader (Approvals)",
    "category": "FOLIO",
    "href": "/invoice_loader_approvals/",
}


class InvoiceLoaderApprovalsPlugin(AirflowPlugin):
    name = "Invoice Loader (Approvals)"
    fastapi_apps = [invoice_loader_approvals_app]
    external_views = [invoice_loader_approvals_view]
