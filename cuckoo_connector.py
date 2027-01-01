# This source file is cuckoo_connector.py.
#
# Copyright (c) 2014-2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions
# and limitations under the License.
#
#
# Phantom App imports
import json
import math
import time

import phantom.app as phantom
import phantom.rules as Rules
import requests
from bs4 import BeautifulSoup
from phantom.action_result import ActionResult
from phantom.base_connector import BaseConnector

import cuckoo_consts as consts


class RetVal(tuple):
    def __new__(cls, val1, val2):
        return tuple.__new__(RetVal, (val1, val2))


class CuckooConnector(BaseConnector):
    def __init__(self):
        # Call the BaseConnectors init first
        super().__init__()

        self._state = None

        # Variable to hold a base_url in case the app makes REST calls
        # Do note that the app json defines the asset config, so please
        # modify this as you deem fit.
        self._base_url = None

    def initialize(self):
        # Load the state in initialize, use it to store data
        # that needs to be accessed across actions
        config = self.get_config()
        self._state = self.load_state()

        self._host = config.get("server")
        self._port = config.get("port")
        requested_https = config.get("use_https")
        allow_insecure_http = config.get("allow_insecure_http", False) is True
        self._use_https = requested_https is not False or not allow_insecure_http
        self._append_uri = config.get("append_uri", "")
        self._web_ui_base_url = config.get("web_ui_base_url")
        self._verify_server_cert = config.get("verify_server_cert", True)
        self._base_url = "{scheme}://{host}:{port}{append_uri}".format(
            scheme="https" if self._use_https else "http",
            host=self._host,
            port=self._port,
            append_uri=self._append_uri,
        )
        self._base_url = self._base_url.rstrip("/")
        self.save_progress(f"Base URL: {self._base_url}")

        self._cuckoo_timeout = config.get("timeout", 60)
        # Validate 'timeout' configuration parameter
        ret_val, self._cuckoo_timeout = self._validate_integer(
            self, self._cuckoo_timeout, consts.TIMEOUT_KEY
        )
        if phantom.is_fail(ret_val):
            return self.get_status()

        self.username = config.get("username")
        self.password = config.get("password")
        self._auth = None
        if not self._use_https and (self.username or self.password):
            return self.set_status(phantom.APP_ERROR, "HTTP Basic authentication requires HTTPS")
        if self.username and self.password:
            self._auth = (self.username, self.password)
        self._version = None

        return phantom.APP_SUCCESS

    def finalize(self):
        # Save the state, this data is saved accross actions and app upgrades
        self.save_state(self._state)
        return phantom.APP_SUCCESS

    def _validate_integer(self, action_result, parameter, key):
        if parameter is not None:
            try:
                if not float(parameter).is_integer():
                    return action_result.set_status(
                        phantom.APP_ERROR, consts.VALID_INTEGER_MSG.format(key=key)
                    ), None

                parameter = int(parameter)
            except BaseException:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.VALID_INTEGER_MSG.format(key=key)
                ), None

            if parameter < 0:
                return action_result.set_status(
                    phantom.APP_ERROR, consts.NON_NEGATIVE_INTEGER_MSG.format(key=key)
                ), None

        return phantom.APP_SUCCESS, parameter

    def _get_error_message_from_exception(self, e):
        """This method is used to get appropriate error message from the exception.
        :param e: Exception object
        :return: error message
        """

        try:
            if e.args:
                if len(e.args) > 1:
                    error_code = e.args[0]
                    error_msg = e.args[1]
                elif len(e.args) == 1:
                    error_code = consts.ERR_CODE_MSG
                    error_msg = e.args[0]
            else:
                error_code = consts.ERR_CODE_MSG
                error_msg = consts.ERR_MSG_UNAVAILABLE
        except BaseException:
            error_code = consts.ERR_CODE_MSG
            error_msg = consts.ERR_MSG_UNAVAILABLE

        try:
            if error_code in consts.ERR_CODE_MSG:
                error_text = f"Error Message: {error_msg}"
            else:
                error_text = f"Error Code: {error_code}. Error Message: {error_msg}"
        except BaseException:
            self.debug_print(consts.PARSE_ERR_MSG)
            error_text = consts.PARSE_ERR_MSG

        return error_text

    def _process_empty_response(self, response, action_result):
        if response.status_code == 200:
            return RetVal(phantom.APP_SUCCESS, {})

        return RetVal(
            action_result.set_status(
                phantom.APP_ERROR,
                f"Status code: {response.status_code}. Empty response and no information in the header",
            ),
            None,
        )

    def _process_html_response(self, response, action_result):
        if response.status_code == 200:
            # Let's actually try to parse it as a json first...
            ret_val, response = self._process_json_response(response, action_result)
            if not phantom.is_fail(ret_val):
                return RetVal(ret_val, response)

        # An html response, treat it like an error
        status_code = response.status_code

        try:
            soup = BeautifulSoup(response.text, "html.parser")
            # Remove the script, style, footer and navigation part from the HTML message
            for element in soup(["script", "style", "footer", "nav"]):
                element.extract()
            error_text = soup.text
            split_lines = error_text.split("\n")
            split_lines = [x.strip() for x in split_lines if x.strip()]
            error_text = "\n".join(split_lines)
        except BaseException:
            error_text = "Cannot parse error details"

        message = f"Status Code: {status_code}. Data from server:\n{error_text}\n"

        message = message.replace("{", "{{").replace("}", "}}")

        return RetVal(action_result.set_status(phantom.APP_ERROR, message), None)

    def _process_json_response(self, r, action_result):
        # Try a json parse
        try:
            resp_json = r.json()
        except Exception as e:
            err = self._get_error_message_from_exception(e)
            return RetVal(
                action_result.set_status(
                    phantom.APP_ERROR, f"Unable to parse JSON response. {err}"
                ),
                None,
            )

        # Please specify the status codes here
        if 200 <= r.status_code < 399:
            return RetVal(phantom.APP_SUCCESS, resp_json)

        # You should process the error returned in the json
        message = "Error from server. Status Code: {} Data from server: {}".format(
            r.status_code, r.text.replace("{", "{{").replace("}", "}}")
        )

        return RetVal(action_result.set_status(phantom.APP_ERROR, message), None)

    def _process_response(self, r, action_result):
        # store the r_text in debug data, it will get dumped in the logs if the action fails
        if hasattr(action_result, "add_debug_data"):
            action_result.add_debug_data({"r_status_code": r.status_code})
            action_result.add_debug_data({"r_text": r.text})
            action_result.add_debug_data({"r_headers": r.headers})

        # Process each 'Content-Type' of response separately

        # Process a json response
        if "json" in r.headers.get("Content-Type", ""):
            return self._process_json_response(r, action_result)

        # Process an HTML resonse, Do this no matter what the api talks.
        # There is a high chance of a PROXY in between phantom and the rest of
        # world, in case of errors, PROXY's return HTML, this function parses
        # the error and adds it to the action_result.
        if "html" in r.headers.get("Content-Type", ""):
            return self._process_html_response(r, action_result)

        # it's not content-type that is to be parsed, handle an empty response
        if not r.text:
            return self._process_empty_response(r, action_result)

        # everything else is actually an error at this point
        message = "Can't process response from server. Status Code: {} Data from server: {}".format(
            r.status_code, r.text.replace("{", "{{").replace("}", "}}")
        )

        return RetVal(action_result.set_status(phantom.APP_ERROR, message), None)

    def _make_rest_call(
        self,
        endpoint,
        action_result,
        headers=None,
        params=None,
        data=None,
        json=None,
        files=None,
        method="get",
    ):
        resp_json = None

        try:
            request_func = getattr(requests, method)
        except AttributeError:
            return RetVal(
                action_result.set_status(phantom.APP_ERROR, f"Invalid method: {method}"), resp_json
            )

        # Create a URL to connect to
        url = f"{self._base_url}{endpoint}"

        try:
            r = request_func(
                url,
                auth=self._auth,
                data=data,
                json=json,
                headers=headers,
                verify=self._verify_server_cert,
                params=params,
                files=files,
            )
        except requests.exceptions.InvalidURL:
            error_message = f"Error connecting to server. Invalid URL: {url}"
            return RetVal(action_result.set_status(phantom.APP_ERROR, error_message), resp_json)
        except requests.exceptions.InvalidSchema:
            error_message = (
                f"Error connecting to server. No connection adapters were found for {url}"
            )
            return RetVal(action_result.set_status(phantom.APP_ERROR, error_message), resp_json)
        except requests.exceptions.ConnectionError:
            error_message = (
                f"Error connecting to server. Connection Refused from the Server for {url}"
            )
            return RetVal(action_result.set_status(phantom.APP_ERROR, error_message), resp_json)
        except Exception as e:
            err = self._get_error_message_from_exception(e)
            return RetVal(
                action_result.set_status(phantom.APP_ERROR, f"Error Connecting to server. {err}"),
                resp_json,
            )

        return self._process_response(r, action_result)

    def _check_version(self, action_result):
        self.save_progress("Checking Cuckoo Version")
        ret_val, response = self._make_rest_call("/cuckoo/status", action_result)
        if phantom.is_fail(ret_val):
            return ret_val

        try:
            version = response["version"]
        except KeyError:
            return action_result.set_status(
                phantom.APP_ERROR, "Error retrieving version information"
            )

        self._version = version
        self.save_progress(f"Using Version: {version}")
        return phantom.APP_SUCCESS

    def _queue_analysis(self, action_result, object_type, **kwargs):
        ret_val, response = self._make_rest_call(
            f"/tasks/create/{object_type}", action_result, method="post", **kwargs
        )
        if phantom.is_fail(ret_val):
            return ret_val, None

        task_ids = response.get("task_ids")
        if type(task_ids) is list:
            if len(task_ids) > 0:
                return phantom.APP_SUCCESS, task_ids

            else:
                return action_result.set_status(
                    phantom.APP_ERROR, "Retrieved zero length task id list"
                ), []

        try:
            return phantom.APP_SUCCESS, response["task_id"]
        except KeyError:
            return action_result.set_status(phantom.APP_ERROR, "Unable to retrieve 'task id'"), None

    def _poll_for_task(self, action_result, task_id, key=""):
        max_count = math.ceil(self._cuckoo_timeout / consts.POLL_SLEEP_SECS)

        result_data = {}

        summary = action_result.update_summary({})
        summary[consts.TARGET_KEY] = key
        summary[consts.TASK_ID_KEY] = task_id
        if self._web_ui_base_url:
            summary[consts.RESULTS_URL_KEY] = "{}/analysis/{}".format(
                self._web_ui_base_url.rstrip("/"), task_id
            )

        count = 1
        while count <= max_count:
            self.save_progress(f"Polling for task: Attempt {count} of {max_count}")
            ret_val, response = self._make_rest_call(f"/tasks/view/{task_id}", action_result)
            if phantom.is_fail(ret_val):
                return action_result.get_status()

            try:
                result_data[consts.RESULT_STATUS_KEY] = response[consts.RESPONSE_TASK_KEY]
            except KeyError:
                return action_result.set_status(
                    phantom.APP_ERROR, "Error occurred while fetching 'task status'"
                )
            try:
                status = response[consts.RESPONSE_TASK_KEY][consts.RESPONSE_STATUS_KEY]
            except KeyError:
                return action_result.set_status(
                    phantom.APP_ERROR, "Error occurred while fetching 'status'"
                )

            if status in consts.CUCKOO_POLL_STATES:
                count += 1
                time.sleep(consts.POLL_SLEEP_SECS)
            elif status in consts.CUCKOO_DONE_STATES:
                ret_val, response = self._make_rest_call(f"/tasks/report/{task_id}", action_result)
                if phantom.is_fail(ret_val):
                    return action_result.get_status()
                result_data[consts.RESULT_REPORT_KEY] = response
                action_result.add_data(result_data)
                return action_result.set_status(phantom.APP_SUCCESS)
        # Timed out
        action_result.add_data(result_data)
        return action_result.set_status(
            phantom.APP_SUCCESS, "Polling timed out, continue with get report"
        )

    def _handle_test_connectivity(self, param):
        action_result = self.add_action_result(ActionResult(dict(param)))
        ret_val = self._check_version(action_result)
        if phantom.is_fail(ret_val):
            self.save_progress("Test Connectivity Failed")
            return action_result.get_status()

        self.save_progress("Test Connectivity Passed")
        return action_result.set_status(phantom.APP_SUCCESS)

    def _handle_detonate_file(self, param):
        action_result = self.add_action_result(ActionResult(dict(param)))
        ret_val = self._check_version(action_result)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        vault_id = param["vault_id"]
        file_name = param.get("file_name")
        dozip = param.get("zip_and_encrypt", False)
        zip_password = param.get("zip_password") or "infected"

        try:
            self.debug_print("Rules.vault_info start")
            success, message, vault_info = Rules.vault_info(vault_id=vault_id)
            self.debug_print(
                f"Rules.vault_info results: success: {success}, message: {message}, info: {vault_info}"
            )
        except requests.exceptions.HTTPError:
            error_message = f"Invalid Vault ID: {vault_id}"
            return action_result.set_status(phantom.APP_ERROR, error_message)
        except Exception as e:
            err = self._get_error_message_from_exception(e)
            return action_result.set_status(phantom.APP_ERROR, f"Error opening file. {err}")

        if not vault_info:
            return action_result.set_status(phantom.APP_ERROR, "Invalid Vault ID")

        try:
            vault_info = list(vault_info)
            file_info = vault_info[0]
        except Exception as e:
            err = self._get_error_message_from_exception(e)
            return action_result.set_status(
                phantom.APP_ERROR, f"Error occurred while getting 'File Info'. {err}"
            )

        try:
            file_path = file_info["path"]
        except KeyError:
            return action_result.set_status(
                phantom.APP_ERROR, "Error occurred while getting 'File Path'"
            )

        if not file_name:
            try:
                file_name = file_info["name"]
            except KeyError:
                return action_result.set_status(
                    phantom.APP_ERROR, "Error occurred while getting 'File Name'"
                )

        try:
            payload = open(file_path, "rb")
        except Exception as e:
            err = self._get_error_message_from_exception(e)
            return action_result.set_status(phantom.APP_ERROR, f"Error opening file. {err}")

        if dozip:
            try:
                import zip_and_encrypt as z

                zae = z.zip_and_encrypt("/tmp/phcuckoo_app_", zip_password)
                zae.add(file_path)
                payload = zae.archive_fp

            except Exception as e:
                err = self._get_error_message_from_exception(e)
                return action_result.set_status(phantom.APP_ERROR, err)

        files = {"file": (file_name, payload)}

        ret_val, task_id = self._queue_analysis(action_result, "file", files=files)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        return self._poll_for_task(action_result, task_id, key=file_name)

    def _handle_detonate_url(self, param):
        action_result = self.add_action_result(ActionResult(dict(param)))
        ret_val = self._check_version(action_result)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        url = param["url"]

        data = {"url": url}

        ret_val, task_id = self._queue_analysis(action_result, "url", data=data)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        return self._poll_for_task(action_result, task_id, key=url)

    def _handle_submit_strings(self, param):
        action_result = self.add_action_result(ActionResult(dict(param)))
        ret_val = self._check_version(action_result)
        if phantom.is_fail(ret_val):
            return ret_val

        strings = "\n".join(map(lambda x: x.strip(), param["url"].split()))
        strings = "\n".join(map(lambda x: x.strip(), strings.split(",")))
        strings = list(map(lambda x: x.strip(), strings.split("\n")))

        if len(strings) == 0 or len(strings[0]) == 0:
            return action_result.set_status(phantom.APP_ERROR, "Empty 'url' parameter")

        files = {"strings": (None, strings[0])}
        ret_val, task_ids = self._queue_analysis(action_result, "submit", files=files)
        if phantom.is_fail(ret_val):
            return ret_val
        return self._poll_for_task(action_result, task_ids[0], key=strings[0])

    def _handle_get_report(self, param):
        action_result = self.add_action_result(ActionResult(dict(param)))
        ret_val = self._check_version(action_result)
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        ret_val, task_id = self._validate_integer(action_result, param["id"], "Task ID")
        if phantom.is_fail(ret_val):
            return action_result.get_status()

        return self._poll_for_task(action_result, task_id)

    def handle_action(self, param):
        ret_val = phantom.APP_SUCCESS

        # Get the action that we are supposed to execute for this App Run
        action_id = self.get_action_identifier()

        self.debug_print("action_id", self.get_action_identifier())

        if action_id == "test_connectivity":
            ret_val = self._handle_test_connectivity(param)

        elif action_id == "detonate_file":
            ret_val = self._handle_detonate_file(param)

        elif action_id == "get_report":
            ret_val = self._handle_get_report(param)

        elif action_id == "detonate_url":
            ret_val = self._handle_detonate_url(param)

        elif action_id == "submit_strings":
            ret_val = self._handle_submit_strings(param)

        return ret_val


if __name__ == "__main__":
    import argparse
    import sys

    import pudb

    pudb.set_trace()

    argparser = argparse.ArgumentParser()

    argparser.add_argument("input_test_json", help="Input Test JSON file")
    argparser.add_argument("-u", "--username", help="username", required=False)
    argparser.add_argument("-p", "--password", help="password", required=False)
    argparser.add_argument(
        "-v", "--verify", action="store_true", help="verify", required=False, default=False
    )

    args = argparser.parse_args()
    session_id = None

    username = args.username
    password = args.password
    verify = args.verify

    if username is not None and password is None:
        # User specified a username but not a password, so ask
        import getpass

        password = getpass.getpass("Password: ")

    if username and password:
        try:
            login_url = BaseConnector._get_phantom_base_url() + "/login"
            print("Accessing the Login page")
            # nosemgrep: python.requests.best-practice.use-timeout.use-timeout  # noqa: ERA001
            r = requests.get(login_url, verify=verify)
            csrftoken = r.cookies["csrftoken"]

            data = dict()
            data["username"] = username
            data["password"] = password
            data["csrfmiddlewaretoken"] = csrftoken

            headers = dict()
            headers["Cookie"] = "csrftoken=" + csrftoken
            headers["Referer"] = login_url

            print("Logging into Platform to get the session id")
            r2 = requests.post(
                login_url,  # nosemgrep: python.requests.best-practice.use-timeout.use-timeout
                verify=verify,
                data=data,
                headers=headers,
            )
            session_id = r2.cookies["sessionid"]
        except Exception as e:
            print("Unable to get session id from the platfrom. Error: " + str(e))
            sys.exit(1)

    if len(sys.argv) < 2:
        print("No test json specified as input")
        sys.exit(0)

    with open(sys.argv[1]) as f:
        in_json = f.read()
        in_json = json.loads(in_json)
        print(json.dumps(in_json, indent=4))

        connector = CuckooConnector()
        connector.print_progress_message = True

        if session_id is not None:
            in_json["user_session_token"] = session_id

        ret_val = connector._handle_action(json.dumps(in_json), None)
        print(json.dumps(json.loads(ret_val), indent=4))

    sys.exit(0)
