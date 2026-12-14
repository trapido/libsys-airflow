from airflow.plugins_manager import AirflowPlugin

from libsys_airflow.plugins.license_terms_loader.license_terms_loader_view import app

license_terms_loader_app = {
    "app": app,
    "url_prefix": "/license_terms_loader",
    "name": "License Terms Loader",
}

license_terms_loader_view = {
    "name": "License Terms Loader",
    "category": "FOLIO",
    "href": "/license_terms_loader/",
}


class LicenseTermsLoaderPlugin(AirflowPlugin):
    name = "License Terms Loader"
    fastapi_apps = [license_terms_loader_app]
    external_views = [license_terms_loader_view]
