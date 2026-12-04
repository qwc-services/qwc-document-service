import atexit
import glob
import json
import multiprocessing
import os
import shutil
import tempfile
import traceback
from concurrent.futures.process import BrokenProcessPool

import jpype
import requests
from flask import Flask, jsonify, make_response, request, send_file
from flask_restx import Resource, fields
from qwc_services_core.api import Api
from qwc_services_core.app import app_nocache
from qwc_services_core.auth import auth_manager, get_identity, optional_auth
from qwc_services_core.permissions_reader import PermissionsReader
from qwc_services_core.runtime_config import RuntimeConfig
from qwc_services_core.tenant_handler import TenantHandler, TenantPrefixMiddleware, TenantSessionInterface

from report_compiler import ReportCompiler


class PrefixMiddleware:
    def __init__(self, app, prefix):
        self.app = app
        self.prefix = prefix.rstrip("/")

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        script_name = environ.get("SCRIPT_NAME", "")

        if path.startswith(self.prefix):
            environ["SCRIPT_NAME"] = script_name + self.prefix
            environ["PATH_INFO"] = path[len(self.prefix):] or "/"
        else:
            # internal call → no prefix
            environ["SCRIPT_NAME"] = ""

        return self.app(environ, start_response)

# Flask application
app = Flask(__name__)

app_nocache(app)
api = Api(app, version='1.0', title='Document service API',
          description="""API for QWC Document service.

The document service delivers reports from the Jasper reporting service.
          """,
          default_label='Document operations', doc='/api/')
app.config.SWAGGER_UI_DOC_EXPANSION = 'list'

# disable verbose 404 error message
app.config['ERROR_404_HELP'] = False

auth = auth_manager(app, api)

tenant_handler = TenantHandler(app.logger)
app.wsgi_app = TenantPrefixMiddleware(app.wsgi_app)
app.session_interface = TenantSessionInterface()

app.wsgi_app = PrefixMiddleware(app.wsgi_app, os.environ.get('SERVICE_MOUNTPOINT', ''))

def get_identity_or_auth(config):
    identity = get_identity()
    if not identity and config.get("basic_auth_login_url"):
        # Check for basic auth
        auth = request.authorization
        if auth:
            headers = {}
            if tenant_handler.tenant_header:
                # forward tenant header
                headers[tenant_handler.tenant_header] = tenant_handler.tenant()
            for login_url in config.get("basic_auth_login_url"):
                app.logger.debug(f"Checking basic auth via {login_url}")
                data = {'username': auth.username, 'password': auth.password}
                resp = requests.post(login_url, data=data, headers=headers)
                if resp.ok:
                    json_resp = json.loads(resp.text)
                    app.logger.debug(json_resp)
                    return json_resp.get('identity')
            # Return WWW-Authenticate header, e.g. for browser password prompt
            # raise Unauthorized(
            #     www_authenticate='Basic realm="Login Required"')
    return identity

class Worker:

    @staticmethod
    def init_worker():
        app.logger.debug("Starting JVM")
        libdir = os.path.join(os.path.dirname(__file__), 'libs')
        classpath = glob.glob(os.path.join(libdir, '*.jar'))
        classpath.append(libdir)

        max_memory = os.environ.get('MAX_MEMORY', '1024M')
        app.logger.info("The maximum Java heap size is set to '%s'", max_memory)

        jpype.startJVM(
            "-DJava.awt.headless=true",
            f"-Xmx{max_memory}",
            "-Djava.util.logging.config.file=" + os.path.join(libdir, "logging.properties"),
            classpath=classpath
        )

        # register cleanup
        atexit.register(Worker.cleanup_worker)

    @staticmethod
    def cleanup_worker():
        if jpype.isJVMStarted():
            app.logger.debug("Shutting down JVM...")
            jpype.shutdownJVM()

    @staticmethod
    def process_job(config, permitted_resources, tenant, template, args, format):
        try:
            tmpdir = tempfile.mkdtemp()
            jpype.java.lang.System.setOut(jpype.java.io.PrintStream(jpype.java.io.File(os.path.join(tmpdir, "stdout"))))
            jpype.java.lang.System.setErr(jpype.java.io.PrintStream(jpype.java.io.File(os.path.join(tmpdir, "stderr"))))

            locale = config.get('locale')
            lang, country = locale.split("_")
            Locale = jpype.java.util.Locale
            Locale.setDefault(Locale(lang, country))
            app.logger.info(f"JVM locale: {Locale.getDefault()}")

            report_compiler = ReportCompiler(app.logger)
            result = report_compiler.get_document(config, permitted_resources, tenant, template, args, format)

            try:
                with open(os.path.join(tmpdir, "stdout")) as fh:
                    app.logger.debug("JVM stdout:\n" + fh.read())
            except Exception:
                pass
            try:
                with open(os.path.join(tmpdir, "stderr")) as fh:
                    app.logger.debug("JVM stderr:\n" + fh.read())
            except Exception:
                pass
            shutil.rmtree(tmpdir)

        except Exception as e:
            app.logger.debug(str(e))
            app.logger.debug(traceback.format_exc())
            result = 500, "Failed to compile report"

        return result


pool = multiprocessing.Pool(
    processes=1, initializer=Worker.init_worker
)

def recreate_pool():
    global pool
    pool.terminate()
    pool.join()
    pool = multiprocessing.Pool(
        processes=1, initializer=Worker.init_worker
    )

# routes
@api.route('/<path:template>')
@api.param('template', 'The report template')
class Document(Resource):
    @api.doc('document')
    @optional_auth
    def get(self, template):
        """Return report with specified template.

        The extension is inferred from the template name, and defaults to PDF.

        Query parameters are passed to the reporting engine.
        """
        tenant = tenant_handler.tenant()
        config_handler = RuntimeConfig("document", app.logger, 'qwc-document-service.json')
        config = config_handler.tenant_config(tenant)
        identity = get_identity_or_auth(config)
        permissions_handler = PermissionsReader(tenant, app.logger)
        permitted_resources = permissions_handler.resource_permissions(
            'document_templates', identity
        )

        pos = template.rfind('.')
        if pos != -1:
            format = template[pos + 1:]
            template = template[:pos]
        else:
            format = 'pdf'

        supported_formats = {
            "pdf": "application/pdf",
            "html": "text/html",
            "csv": "text/csv",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "ods": "application/vnd.oasis.opendocument.spreadsheet",
            "odt": "application/vnd.oasis.opendocument.text",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "rtf": "application/rtf",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xml": "application/xml"
        }
        if format not in supported_formats:
            app.logger.warning(f"Unsupported format: {format}")
            return make_response(f"Unsupported format: {format}", 400)

        # Try 3 times
        for i in range(3):
            app.logger.debug(f"Launching job attempt {i}...")
            try:
                code, result = pool.apply(
                    Worker.process_job,
                    args=(config, permitted_resources, tenant, template, dict(request.args), format)
                )
                break
            except (BrokenProcessPool, EOFError):
                recreate_pool()
        else:
            code = 500
            result = "Internal server error"

        if code == 200:
            return send_file(
                result,
                download_name=template + "." + format,
                as_attachment=True,
                mimetype=supported_formats[format]
            )
        else:
            return make_response(result, code)

""" service info endpoint """
@api.route("/service_info")
class ServiceInfo(Resource):
    def get(self):
        return jsonify({
            "name": "document"
        })

""" schema endpoint """
@api.route("/schema.json")
class ConfigSchema(Resource):
    def get(self):
        with open(RuntimeConfig.schema_path('qwc-document-service.json')) as fh:
            return jsonify(json.load(fh))

""" config validation endpoint """
@api.route("/validate_config")
class ValidateConfig(Resource):
    @api.expect((fields.Raw(), "JSON service config"))
    def post(self):
        handler = RuntimeConfig("document", app.logger, 'qwc-document-service.json')
        config = request.get_json()
        if config is None:
            return jsonify({"errors": "Invalid or missing JSON payload"}), 400

        return jsonify(handler.validate(config))

""" readyness probe endpoint """
@app.route("/ready", methods=['GET'])
def ready():
    return jsonify({"status": "OK"})


""" liveness probe endpoint """
@app.route("/healthz", methods=['GET'])
def healthz():
    return jsonify({"status": "OK"})


# local webserver
if __name__ == '__main__':
    print("Starting GetDocument service...")
    app.run(host='localhost', port=os.environ.get("FLASK_RUN_PORT", 5000), debug=True)
