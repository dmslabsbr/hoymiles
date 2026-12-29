"""
Main API for Hoymiles
"""

import hashlib
import json
import logging
import math
import sys
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import requests
from argon2.low_level import Type, hash_secret_raw
from const import (
    BASE_URL,
    DATA_FIND_DETAILS,
    GET_ALL_DEVICE_API,
    GET_DATA_API,
    HEADER_DATA,
    HEADER_LOGIN,
    HTTP_STATUS_CODE,
    LIVE_DATA_VARIANTS,
    LOCAL_TIMEZONE,
    LOGIN_API,
    SETTING_BATTERY_CONFIG,
    STATION_FIND,
)

module_logger = logging.getLogger("HoymilesAdd-on.hoymilesapi")


REAL_POWER_KEYS = (
    "real_power",
    "real_power_kw",
    "real_power_measurement",
    "real_power_total_increasing",
    "power_ratio",
)


# Seconds between two logins caused by a rejected token, protects the account
TOKEN_RENEWAL_PAUSE = 60


def to_watts(value):
    """Return a finite, non-negative number or None"""
    try:
        watts = float(value)
    except (TypeError, ValueError):
        return None
    return watts if math.isfinite(watts) and watts >= 0 else None


class SingletonMeta(type):
    _instances = {}

    def __call__(cls, *args, **kwargs):
        """
        Possible changes to the value of the `__init__` argument do not affect
        the returned instance.
        """
        if cls not in cls._instances:
            instance = super().__call__(*args, **kwargs)
            cls._instances[cls] = instance
        return cls._instances[cls]


class ConnectionHM(metaclass=SingletonMeta):
    token = None
    # Shared by all plants and threads: only one login at a time
    lock = threading.Lock()
    last_renewal = None


class PlantObject:
    """Generic class for devices in plant"""

    data = {"connect": ""}

    def __init__(self, data: dict) -> None:
        self.id = data["id"]  # pylint: disable=invalid-name
        self.sn = data["sn"]  # pylint: disable=invalid-name
        self.soft_ver = data["soft_ver"]
        self.hard_ver = data["hard_ver"]
        if data["warn_data"].get("connect", False):
            self.data["connect"] = "ON"
        else:
            self.data["connect"] = "OFF"
        self.uuid = str(uuid.uuid1())
        self.err_code = 0
        self.err_msg = ""


class Dtu(PlantObject):
    """Class representig DTU device"""

    def __init__(self, dtu_data: dict) -> None:
        super(Dtu, self).__init__(dtu_data)
        self.model_no = dtu_data["model_no"]


class Micros(PlantObject):
    """Class representig Microinverter device"""

    data = {"connect": "", "alarm_code": 0, "alarm_string": ""}

    def __init__(self, micro_data: dict) -> None:
        super(Micros, self).__init__(micro_data)
        self.init_hard_no = micro_data["model_no"]


class BMS(PlantObject):
    """Class representig Microinverter device"""

    data = {"connect": "", "alarm_code": 0, "alarm_string": ""}

    def __init__(self, bms_data: dict) -> None:
        super(BMS, self).__init__(bms_data)
        self.model = "battery"
        self.reserve_soc = 30
        self.max_power = 80


class RequestHandler(object):
    """Class for handling API requests"""

    def __init__(self):

        self.logger = logging.getLogger("HoymilesAdd-on.hoymilesapi.RequestHandler")

    def send_post_request(self, url: str, header: dict, payload: str):
        """Send post API request

        Args:
            url (str): Full API url
            header (dict): message header
            payload (str): payload

        Returns:
            _type_: _description_
        """
        return self.send_request(url, header, payload, rtype="POST")

    def send_options_request(self, url: str, header: dict, payload: str):
        """Send options API request

        Args:
            url (str): Full API url
            header (dict): message header
            payload (str): payload

        Returns:
            _type_: _description_
        """
        return self.send_request(url, header, payload, rtype="OPTIONS")

    def send_request(self, url: str, header: dict, payload: str, rtype: str):
        """_summary_

        Args:
            url (str): Full API url
            header (dict): message header
            payload (str): payload
            rtype (str): Request type

        Returns:
            _type_: _description_
        """
        self.logger.info(f"Loading: {url}")
        sess = requests.Session()
        self.logger.debug(f"payload: {payload}")
        req = requests.Request(
            rtype, url, headers=header, data=payload.replace("\n", "").encode("utf-8")
        )
        sess = requests.Session()
        prepped = req.prepare()
        self.logger.debug(prepped.headers)
        try:
            response = sess.send(prepped)
            ret = {}
            if response.status_code != 200:
                self.logger.error(f"Access error: {url}")
                self.logger.error(
                    f"Status code: {response.status_code}"
                    + f"{HTTP_STATUS_CODE.get(response.status_code, 1000)}"
                )
            else:
                ret = response.content
                self.logger.debug(f"content: {response.content}")
            return ret, response.status_code
        except Exception as err:
            self.logger.error(err)
            return {}, -1

    def send_payload(self, api: str, header: dict, payload: str) -> dict:
        """Send api payload

        Args:
            api (str): part of api adress
            header (dict): message header
            payload (str): payload

        Returns:
            dict: _description_
        """
        # retv = self.pega_url_json_dic(BASE_URL + api, header, payload)
        retv, s_code = self.send_request(BASE_URL + api, header, payload, "POST")
        if s_code == 200:
            try:
                retv = json.loads(retv)
                if "status" in retv.keys():
                    if retv["status"] != "0":
                        self.logger.debug(
                            f"{api} Error: {retv['status']} {retv['message']}"
                        )
                        # status 100 (token rejected) is handled by Hoymiles.send_payload
                        if retv["status"] == "3":
                            self.logger.error("Wrong plant id!!")
                            sys.exit(0)
                else:
                    self.logger.error("I can't connect!")
            except Exception:
                self.logger.error(f"There was an error in retv {retv}")
                return {}
        return retv


class ArgonToken(object):
    """Class for handling argon2 token"""

    def __init__(self) -> None:
        self.logger = logging.getLogger("HoymilesAdd-on.hoymilesapi.ArgonToken")
        self._request_handler = RequestHandler()

    def compute_ch(self, password: str, a: str) -> str:
        """Compute ch value for login

        Returns:
            str: ch value
        """
        salt = bytes.fromhex(a)

        raw = hash_secret_raw(
            secret=password.encode("utf-8"),
            salt=salt,
            time_cost=3,
            memory_cost=32768,
            parallelism=1,
            hash_len=32,
            type=Type.ID,
        )

        return raw.hex()

    def pre_insp(self, user: str):
        url = BASE_URL + "/iam/pub/3/auth/pre-insp"
        header = dict(HEADER_LOGIN)
        payload = json.dumps({"u": user})

        content, status = self._request_handler.send_post_request(url, header, payload)
        if status != 200:
            return None

        data = json.loads(content)
        if data.get("status") != "0":
            return None

        return data.get("data")

    def get_token(self, user, password) -> bool:
        insp = self.pre_insp(user)
        if insp is None:
            return False, ""

        n = insp.get("n")
        a = insp.get("a")

        if not n or not a:
            self.logger.error("Failed to get n or a for token computation")
            return False, ""
        ch = self.compute_ch(password, a)

        payload = json.dumps({"u": user, "ch": ch, "n": n})

        header = dict(HEADER_LOGIN)
        url = BASE_URL + "/iam/pub/3/auth/login"

        content, status = self._request_handler.send_post_request(url, header, payload)
        if status != 200:
            self.logger.error("Login request failed")
            return False, ""

        data = json.loads(content)

        if data.get("status") != "0":
            self.logger.error(f"Login failed: {data.get('message')}")
            return False, ""

        token = data["data"].get("token", "")
        if not token:
            self.logger.error("No token received")
            return False, token
        self.logger.info("I got the token!! :-)")
        return True, token


class LegacyToken(object):
    def __init__(self) -> None:
        self.logger = logging.getLogger("HoymilesAdd-on.hoymilesapi.LegacyToken")
        self._request_handler = RequestHandler()

    def get_token(self, user: str, password: str) -> bool:
        """Getter for token

        Returns:
            bool: Status of getting token operation
            token: token string
        """
        # user = self._config["HOYMILES_USER"]
        pass_hash = hashlib.md5(password.encode())  # b'senhadohoymiles'
        pass_hex = pass_hash.hexdigest()

        ret = False
        token = ""
        payload = json.dumps({"user_name": user, "password": pass_hex})
        header = dict(HEADER_LOGIN)
        login, s_code = self._request_handler.send_post_request(
            BASE_URL + LOGIN_API, header, payload
        )
        if s_code == 200:
            json_res = json.loads(login)
            if json_res["status"] == "0":
                token = json_res["data"]["token"]
                ret = True
                self.logger.info("I got the token!!  :-)")
                if not token:
                    self.logger.error("No response")
                    ret = False
            elif json_res["status"] == "1":
                token = ""
                self.logger.error("Wrong user/password")
        else:
            token = ""
            self.logger.error(
                f"Wrong user/password {s_code} {HTTP_STATUS_CODE.get(s_code, 1000)}"
            )
        return ret, token


class Hoymiles(object):
    """Class for getting data from S-Miles Cloud"""

    data_dict = {"last_time": "", "load_time": "", "load_cnt": 0}

    def __init__(self, plant_id, config, g_envios, tries=5, meter=False) -> None:
        global BASE_URL
        self.plant_id = plant_id
        self.connection = ConnectionHM()
        self._tries = tries
        self.logger = logging.getLogger("HoymilesAdd-on.hoymilesapi.Hoymiles")
        self.count_station_real_data = {}
        self._config = config
        self.g_envios = g_envios
        self.solar_data = {}
        self.load_cnt = 0
        self.dtu_list = []
        self.micro_list = []
        self.bms_list = []
        self.bms_present = False
        self.meter = meter
        self.uuid = str(uuid.uuid1())
        if self._config.get("USE_ESTAR"):
            BASE_URL = "https://monitor.estarpower.com/platform/api/gateway/"

        cnt = 0
        self._request_handler = RequestHandler()
        while True:
            status, self.connection.token = self.get_token()
            if not status:
                self.logger.error("I can't get access token")
                if cnt >= self._tries:
                    exit()
                time.sleep(60000)
                cnt += 1
            else:
                break

    def send_payload(self, api: str, header: dict, payload: str) -> dict:
        """Send api payload

        Args:
            api (str): part of api adress
            header (dict): message header
            payload (str): payload

        Returns:
            dict: _description_
        """
        token = self.connection.token
        header = {**header, "Authorization": token}
        retv = self._request_handler.send_payload(api, header, payload)
        if not self._token_rejected(retv):
            return retv
        if self.renew_token(token):
            header["Authorization"] = self.connection.token
            retv = self._request_handler.send_payload(api, header, payload)
            if not self._token_rejected(retv):
                return retv
        self.logger.error(f"Token rejected, no data from {api}")
        return {}

    @staticmethod
    def _token_rejected(answer) -> bool:
        """The cloud reports an expired or replaced token with status 100"""
        return isinstance(answer, dict) and str(answer.get("status")) == "100"

    def renew_token(self, rejected: str) -> bool:
        """Log in again after the cloud rejected a token.

        Args:
            rejected (str): the token that was rejected

        Returns:
            bool: True if a different token is available now
        """
        with self.connection.lock:
            if self.connection.token != rejected:
                return True  # another thread was faster
            last = self.connection.last_renewal
            if last is not None and time.monotonic() - last < TOKEN_RENEWAL_PAUSE:
                return False
            self.connection.last_renewal = time.monotonic()
            self.logger.info("Token rejected by the cloud, logging in again")
            return self._login()

    def get_token(self) -> bool:
        """Getter for token

        Returns:
            bool: Status of getting token operation
        """
        status, token = ArgonToken().get_token(
            self._config["HOYMILES_USER"], self._config["HOYMILES_PASSWORD"]
        )
        if status:
            return True, token

        return LegacyToken().get_token(
            self._config["HOYMILES_USER"], self._config["HOYMILES_PASSWORD"]
        )

    def update_token(self) -> bool:
        """Update token in connection object

        Returns:
            bool: Status of getting token operation
        """
        with self.connection.lock:
            return self._login()

    def _login(self) -> bool:
        """Get and store a new token. Errors must not end the calling thread."""
        try:
            status, token = self.get_token()
        except Exception as err:
            self.logger.error(f"Login failed: {type(err).__name__}")
            return False
        if status:
            self.connection.token = token
            return True
        return False

    def get_solar_data(self) -> dict:
        """Get solar data

        Returns:
            dict: data returned by API
        """
        status, self.solar_data = self.request_solar_data()
        if status == 0:
            self.data_dict["load_time"] = datetime.today().strftime("%Y-%m-%d %H:%M:%S")
            self.data_dict["load_cnt"] += 1

            self.logger.debug(f"solar_data: {self.solar_data}")
            power_known = self.fill_live_power(self.solar_data)

            capacity = float(self.solar_data["capacitor"])

            if capacity == 0:
                self.logger.error(f"Error capacitor: {capacity}")
            else:
                self.solar_data = self.adjust_solar_data(self.solar_data)
                if not power_known:
                    # null is shown as "unknown" in Home Assistant, not as a false 0 W
                    for key in REAL_POWER_KEYS:
                        self.solar_data[key] = None
        return self.solar_data

    def fill_live_power(self, solar_data: dict) -> bool:
        """Replace an empty or zero real_power with the value of the live data.

        For some plants (seen with MS-A2 batteries) the cloud always reports
        real_power = 0 here, while the live data hold the real value.

        Returns:
            bool: False if the current power could not be determined
        """
        if to_watts(solar_data.get("real_power")) or self._config.get("USE_ESTAR"):
            return True
        solar_data.setdefault("real_power", None)
        live_power = self.request_live_power()
        if live_power is None:
            self.logger.warning("No live data, real_power is unknown")
            return False
        self.logger.info(f"real_power from live data: {live_power} W")
        solar_data["real_power"] = str(live_power)
        reflux_data = solar_data.get("reflux_station_data")
        if reflux_data and not to_watts(reflux_data.get("pv_power")):
            reflux_data["pv_power"] = str(live_power)
        return True

    def request_live_power(self):
        """Get current PV power in watts from the live data.

        Returns:
            float: power, 0 if the plant is offline (night), None if unknown
        """
        offline = False
        for path, body in LIVE_DATA_VARIANTS:
            try:
                data = self.request_live_data(path, body)
            except Exception as err:
                # Only the type: the message may contain the signed address
                self.logger.warning(f"Live data failed: {type(err).__name__}")
                continue
            if data.get("con") == 0:
                offline = True
                continue
            power = to_watts((data.get("power") or {}).get("pv"))
            if power is None:
                power = to_watts((data.get("es") or {}).get("pp"))
            if power is not None:
                return power
        return 0.0 if offline else None

    def request_live_data(self, path: str, body: dict) -> dict:
        """Request the signed address and read the live data from it"""
        token = self.connection.token
        answer = self._post_live(BASE_URL + path, {"sid": self.plant_id})
        if self._token_rejected(answer) and self.renew_token(token):
            answer = self._post_live(BASE_URL + path, {"sid": self.plant_id})
        uri = answer.get("data")
        if isinstance(uri, dict):
            uri = uri.get("uri")
        answer = self._post_live(uri or "", {**body, "sid": self.plant_id})
        if str(answer.get("status", "0")) != "0":
            raise ValueError("live data refused")
        data = answer.get("data", answer)
        if not isinstance(data, dict):
            raise ValueError("live data empty")
        return data

    def _post_live(self, url: str, body: dict) -> dict:
        """Send the token only to Hoymiles, also when redirected"""
        for _ in range(4):
            address = urlsplit(url)
            if address.scheme != "https" or not (address.hostname or "").endswith(
                ".hoymiles.com"
            ):
                raise ValueError("unexpected live data address")
            response = requests.post(
                url,
                json=body,
                headers=self._get_auth_header(),
                timeout=20,
                allow_redirects=False,
            )
            if response.status_code not in (307, 308):
                response.raise_for_status()
                return response.json()
            url = urljoin(url, response.headers["location"])
        raise ValueError("too many redirects")

    def adjust_solar_data(self, solar_data: dict) -> dict:
        """Adjust solar data like unifed measurements units.

        Rename key: capacitor to array_size.  solar_data['capacitor':''] from
        Hoymiles holds PV array size in watts.

        Args:
            solar_data (dict): data returned from API

        Returns:
            dict: adjusted solar data
        """

        real_power = float(solar_data["real_power"]) if solar_data["real_power"] else 0
        array_size = float(solar_data["capacitor"])
        if 0 < array_size < 100:
            array_size = array_size * 1000
        power_ratio = (real_power / array_size) * 100
        power_ratio = round(power_ratio, 1)
        if real_power == 0:
            self.logger.warning("real_power = 0")

        solar_data["real_power"] = str(real_power)
        solar_data["real_power_kw"] = str(round(real_power / 1000, 3))
        solar_data["real_power_measurement"] = str(real_power)
        solar_data["real_power_total_increasing"] = str(real_power)
        solar_data["power_ratio"] = str(power_ratio)
        solar_data["array_size"] = str(array_size)
        solar_data["array_size_kW"] = str(array_size / 1000)
        del solar_data["capacitor"]
        co2 = round(float(solar_data["co2_emission_reduction"]) / 1000000, 5)
        solar_data["co2_emission_reduction"] = str(co2)
        solar_data["today_eq_Wh"] = solar_data["today_eq"]
        solar_data["today_eq"] = str(round(float(solar_data["today_eq"]) / 1000, 2))
        solar_data["month_eq"] = str(round(float(solar_data["month_eq"]) / 1000, 2))
        if solar_data["year_eq"]:
            solar_data["year_eq"] = str(round(float(solar_data["year_eq"]) / 1000, 2))
        solar_data["total_eq"] = str(round(float(solar_data["total_eq"]) / 1000, 2))

        last_data_time = solar_data["last_data_time"]
        last_data_time = datetime.strptime(last_data_time, "%Y-%m-%d %H:%M:%S")
        solar_data["last_data_time"] = last_data_time.replace(
            tzinfo=LOCAL_TIMEZONE
        ).isoformat()
        self.logger.info(f"last_data_time {solar_data['last_data_time']}")
        if self.meter:
            reflux_data = solar_data.get("reflux_station_data")
            if reflux_data:
                solar_data["meter_b_out_eq"] = str(
                    round(float(reflux_data.get("meter_b_out_eq")) / 1000, 2)
                )
                solar_data["meter_b_in_eq"] = str(
                    round(float(reflux_data.get("meter_b_in_eq")) / 1000, 2)
                )
                solar_data["self_eq"] = str(
                    round(float(reflux_data.get("self_eq")) / 1000, 2)
                )
                solar_data["pv_power"] = reflux_data.get("pv_power")
                solar_data["grid_power"] = reflux_data.get("grid_power")
                solar_data["load_power"] = reflux_data.get("load_power")

        if self.bms_present:
            reflux_data = solar_data.get("reflux_station_data")
            if reflux_data:
                solar_data["bms_out_eq"] = str(
                    round(float(reflux_data.get("bms_out_eq")) / 1000, 2)
                )
                solar_data["bms_in_eq"] = str(
                    round(float(reflux_data.get("bms_in_eq")) / 1000, 2)
                )
                solar_data["bms_power"] = reflux_data.get("bms_power")
                solar_data["bms_soc"] = reflux_data.get("bms_soc")

        solar_data.pop("reflux_station_data", None)

        return solar_data

    def _get_auth_header(self):
        """Build header dict with Authorization token"""
        header = dict(HEADER_DATA)
        header["Authorization"] = self.connection.token
        return header

    def request_solar_data(self):
        """Send request for solar data

        Returns:
            _type_: _description_
        """
        payload = json.dumps({"sid": self.plant_id})
        header = self._get_auth_header()

        solar = self.send_payload(GET_DATA_API, header, payload)
        if "status" in solar.keys():
            return int(solar["status"]), solar["data"]
        return -1, {}

    def get_plant_hw(self):
        """Get pland hardware layout and create objects"""
        status, hws_data = self.request_plant_hw()
        if int(status) == 0:
            for hw_data in hws_data:
                try:
                    dtu_data = hw_data
                    self.dtu_list.append(Dtu(dtu_data))
                except Exception as err:
                    self.logger.error(f"request_plant_hw dtu {err}")

                if "children" in hw_data.keys():
                    for micro in hw_data["children"]:
                        self.micro_list.append(Micros(micro))
                        if "children" in hw_data.keys():
                            self.bms_present = True
                            for bms in micro["children"]:
                                self.bms_list.append(BMS(bms))

    def update_devices_status(self):
        """Update status of all plant devices"""
        status, hws_data = self.request_plant_hw()
        if int(status) == 0:
            for hw_data in hws_data:
                for dtu in self.dtu_list:
                    try:
                        if hw_data["sn"] == dtu.sn:
                            if hw_data["warn_data"]["connect"]:
                                dtu.data["connect"] = "ON"
                            else:
                                dtu.data["connect"] = "OFF"
                    except Exception as err:
                        self.logger.error(f"request_plant_hw dtu {err}")

                try:
                    if "children" in hw_data.keys():
                        for micro in hw_data["children"]:
                            for device in self.micro_list:
                                if micro["sn"] == device.sn:
                                    if micro["warn_data"]["connect"]:
                                        device.data["connect"] = "ON"
                                    else:
                                        device.data["connect"] = "OFF"
                except Exception as err:
                    self.logger.warning(f"Faild updating {err}")
                    self.logger.warning("Dump data for analysis")
                    self.logger.warning(f"{hws_data}")

    def request_plant_hw(self):
        """Send request for getting hardware plant list.

        Returns:
            _type_: _description_
        """
        payload = json.dumps({"id": self.plant_id})
        header = self._get_auth_header()
        retv = self.send_payload(GET_ALL_DEVICE_API, header, payload)

        if type(retv) is dict:
            if "status" in retv.keys():
                return retv["status"], retv["data"]
        return "-1", {}

    def verify_plant(self) -> bool:
        """Verify id user has access to plant

        Returns:
            bool: True/False
        """
        payload = json.dumps({"id": self.plant_id})
        header = self._get_auth_header()
        retv = self.send_payload(STATION_FIND, header, payload)
        if "status" in retv.keys() and retv["status"] == "0":
            return True

        return False

    def get_alarms(self):
        """_summary_"""
        header = self._get_auth_header()
        for micro in self.micro_list:
            payload = json.dumps({"id": micro.id})
            retv = self.send_payload(DATA_FIND_DETAILS, header, payload)
            try:
                if retv["data"]["warn_list"]:
                    micro.data["alarm_code"] = int(
                        retv["data"]["warn_list"][0]["err_code"]
                    )
                    micro.data["alarm_string"] = self.get_alarm_description(
                        micro.err_code
                    )
                    micro.data["alarm_string"] += (
                        " " + retv["data"]["warn_list"][0]["wd1"]
                    )
                    micro.data["alarm_string"] += (
                        " " + retv["data"]["warn_list"][0]["wdd2"]
                    )
                    micro.data["alarm_string"] += (
                        " " + retv["data"]["warn_list"][0]["wd2"]
                    )
                else:
                    micro.data["alarm_code"] = 0
                    micro.data["alarm_string"] = ""
            except Exception as err:
                self.logger.warning(f"{err}")

    def get_alarm_description(self, code: int) -> str:
        """Getting alarm description based on id

        Args:
            code (int): error code

        Returns:
            str: error description
        """
        try:
            with open("jsons/micro_codes", "r", encoding="utf-8") as infile:
                for line in infile:
                    error_set = line.split(":")
                    if str(code) in error_set[-1]:
                        return error_set[0]
        except Exception as err:
            self.logger.warning(f"There was a problem while opening error list {err}")
        return ""

    def set_bms_mode(self, mode: int, reserve_soc: int, max_power: int = 0):
        payload_body = {
            "mode": mode,
            "data": {"reserve_soc": reserve_soc},
            "sid": self.plant_id,
        }
        if max_power:
            payload_body["data"]["max_power"] = max_power

        header = self._get_auth_header()

        retv = self.send_payload(
            SETTING_BATTERY_CONFIG, header, json.dumps(payload_body)
        )
