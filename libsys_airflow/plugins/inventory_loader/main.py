from airflow.plugins_manager import AirflowPlugin

from libsys_airflow.plugins.inventory_loader.inventory_loader_view import app

inventory_loader_app = {
    "app": app,
    "url_prefix": "/inventory_loader",
    "name": "Inventory Loader",
}

inventory_loader_view = {
    "name": "Inventory Loader",
    "category": "FOLIO",
    "href": "/inventory_loader/",
}


class InventoryLoaderPlugin(AirflowPlugin):
    name = "Inventory Loader"
    fastapi_apps = [inventory_loader_app]
    external_views = [inventory_loader_view]
