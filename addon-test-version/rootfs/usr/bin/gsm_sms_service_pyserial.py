#!/usr/bin/env python3
"""GSM SMS service using pyserial for Home Assistant addon.

NOTE: SMS reading via AT+CMGL is currently disabled because it causes
modem hangs/crashes on certain hardware (SimTech modems). This is a known
issue. SMS reception will need to be implemented via unsolicited +CMTI
notifications in a future update. SMS sending functionality works fine.
"""

import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
import re
import sys
from threading import Lock, Thread
import time

import requests
import serial  # type: ignore[import-not-found]

# Configure logging
LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

log_level_str = os.environ.get("LOG_LEVEL", "info").lower()
log_level = LOG_LEVELS.get(log_level_str, logging.INFO)

logging.basicConfig(
    level=log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

_LOGGER = logging.getLogger("gsm_sms_service")

# GSM 7-bit alphabet for SMS encoding/decoding
GSM7_ALPHABET = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)

_HEX_RE = re.compile(r"[0-9A-Fa-f]+")


def parse_cmgr_header(line):
    """Split a +CMGR header into fields, keeping quoted commas (timestamps) intact."""
    payload = line.split(":", 1)[1].strip()
    return next(csv.reader([payload], skipinitialspace=True))


def is_ucs2_dcs(dcs):
    """Return True if a 3GPP TS 23.038 data coding scheme indicates UCS2."""
    if not dcs & 0x80:
        return (dcs & 0x0C) == 0x08
    return (dcs & 0xF0) == 0xE0


def decode_ucs2_text(text, udhi=False):
    """Decode text-mode UCS2 hex payload; return the input unchanged if it isn't valid."""
    hex_text = text.strip().strip('"')
    if len(hex_text) % 2 or not _HEX_RE.fullmatch(hex_text):
        return text
    data = bytes.fromhex(hex_text)
    if udhi and data:
        data = data[1 + data[0] :]
    try:
        return data.decode("utf-16-be")
    except UnicodeDecodeError:
        return text


def decode_sms_text(header_fields, text):
    """Decode SMS-DELIVER text using the DCS reported by AT+CSDH=1, if present.

    Deliver header with CSDH=1: stat,oa,alpha,scts,tooa,fo,pid,dcs,sca,tosca,length
    """
    if len(header_fields) < 8 or not header_fields[0].startswith("REC"):
        return text
    try:
        fo = int(header_fields[5])
        dcs = int(header_fields[7])
    except ValueError:
        return text
    if not is_ucs2_dcs(dcs):
        return text
    return decode_ucs2_text(text, udhi=bool(fo & 0x40))


class GSMModem:
    """Handle GSM modem communication via serial port."""

    def __init__(self, device, baudrate=115200):
        """Initialize modem connection."""
        self.device = device
        self.baudrate = baudrate
        self.serial = None
        self.opened = False
        self.read_thread = None
        self.response_lock = Lock()
        self.pending_sms = []  # List of pending SMS indices to read
        self.ok_received = False
        self.prompt_received = False
        self.response_lines = []
        self.sms_list = []
        self.last_sms_text = b""
        self.recording_sms = False

        _LOGGER.info(f"GSM Modem initialized for device: {device}")

    def open(self):
        """Open serial connection to modem."""
        try:
            _LOGGER.info(f"Opening device on {self.device}")
            self.serial = serial.Serial()
            self.serial.port = self.device
            self.serial.baudrate = self.baudrate
            self.serial.parity = serial.PARITY_NONE
            self.serial.bytesize = serial.EIGHTBITS
            self.serial.stopbits = serial.STOPBITS_ONE
            self.serial.xonxoff = False
            self.serial.rtscts = False
            self.serial.dsrdtr = False
            self.serial.timeout = 1

            self.serial.open()

            if self.serial.is_open:
                self.opened = True
                self.serial.flush()
                _LOGGER.info(f"Device opened successfully on {self.device}")

                # Start read thread
                self.read_thread = Thread(target=self._read_loop, daemon=True)
                self.read_thread.start()
                return True
            else:
                _LOGGER.error(f"Device failed to open: {self.device}")
                return False

        except Exception as e:
            _LOGGER.error(f"Exception opening device {self.device}: {e}")
            return False

    def close(self):
        """Close serial connection."""
        if self.serial and self.serial.is_open:
            _LOGGER.info("Closing GSM device")
            self.serial.close()
            self.opened = False

    def _read_loop(self):
        """Background thread to read from serial port."""
        frame = b""

        while self.opened and self.serial and self.serial.is_open:
            try:
                if self.serial.in_waiting >= 1:
                    data = self.serial.read(1)
                    frame += data

                    # Check for prompt (> )
                    if b"> " in frame:
                        self.ok_received = True
                        self.prompt_received = True
                        frame = b""

                    # Check for line ending
                    elif b"\r\n" in frame:
                        line = frame.decode("ascii", errors="ignore").strip()

                        # Store non-empty response lines
                        if line and line not in ["OK", "ERROR"]:
                            self.response_lines.append(line)

                        if "OK" in line:
                            self.ok_received = True
                            if self.recording_sms:
                                # Remove trailing CRLF from SMS text
                                if self.last_sms_text.endswith(b"\r\n\r\n"):
                                    self.last_sms_text = self.last_sms_text[:-4]
                                self.recording_sms = False

                        elif "+CMGL:" in line:
                            # SMS list entry
                            parts = line.split(",")
                            if len(parts) >= 3:
                                msg_id = parts[0].split(":")[1].strip()
                                status = parts[1].strip().strip('"')
                                number = parts[2].strip().strip('"')
                                self.sms_list.append(
                                    {"Id": msg_id, "Number": number, "Status": status}
                                )

                        elif "+CMGR:" in line:
                            # Start recording SMS - save header line
                            self.recording_sms = True
                            self.last_sms_text = (line + "\n").encode("utf-8")

                        elif "+CME ERROR:" in line or "ERROR" in line:
                            _LOGGER.debug(f"Modem error: {line}")
                            self.ok_received = True

                        elif "+CMTI:" in line:
                            # Incoming SMS notification: +CMTI: "SM",5
                            try:
                                parts = line.split(",")
                                if len(parts) >= 2:
                                    index = int(parts[1].strip())
                                    self.pending_sms.append(index)
                                    _LOGGER.info(
                                        f"Incoming SMS notification at index {index}"
                                    )
                            except Exception as e:
                                _LOGGER.error(f"Error parsing +CMTI: {e}")

                        elif self.recording_sms:
                            # This is SMS text content
                            self.last_sms_text += frame

                        frame = b""

                else:
                    time.sleep(0.001)

            except Exception as e:
                _LOGGER.error(f"Error in read loop: {e}")
                time.sleep(0.1)

    def write_command(self, command, timeout=5):
        """Write AT command and wait for OK."""
        if not self.opened or not self.serial:
            return False

        self.ok_received = False
        cmd = command.encode("ascii") + b"\r"

        _LOGGER.debug(f"Sending: {command}")
        try:
            self.serial.write(cmd)
        except Exception as e:
            _LOGGER.error(f"Failed to write command: {e}")
            return False

        # Wait for OK response
        start = time.time()
        while not self.ok_received and (time.time() - start) < timeout:
            time.sleep(0.01)

        if not self.ok_received:
            _LOGGER.warning(f"Command timeout: {command}")

        return self.ok_received

    def write_data(self, data):
        """Write raw data to serial port."""
        if self.opened and self.serial:
            self.serial.write(data)

    def init_modem(self):
        """Initialize modem with AT commands."""
        _LOGGER.info("Initializing GSM modem...")

        # Basic commands only - don't configure SMS storage which might hang
        commands = [
            ("ATZ", "Reset modem", 3),
            ("ATE0", "Disable echo", 2),
            ("AT+CMGF=1", "Set SMS text mode", 2),
            ("AT+CSDH=1", "Show SMS header details (DCS)", 2),
            ("AT+CNMI=2,1,0,0,0", "Enable SMS notifications", 2),
            ("AT+CREG=2", "Enable network registration with location info", 2),
        ]

        for cmd, desc, timeout in commands:
            _LOGGER.debug(f"{desc}: {cmd}")
            if not self.write_command(cmd, timeout=timeout):
                _LOGGER.warning(f"Command may have failed: {cmd}")
            time.sleep(0.2)

        _LOGGER.info("Modem initialization complete")

    def get_imei(self):
        """Get IMEI number."""
        try:
            self.response_lines = []
            if self.write_command("AT+CGSN", timeout=2):
                time.sleep(0.3)
                for line in self.response_lines:
                    if line.strip() and line.strip().isdigit():
                        return line.strip()
        except Exception as e:
            _LOGGER.debug(f"Error getting IMEI: {e}")
        return None

    def get_manufacturer(self):
        """Get manufacturer name."""
        try:
            self.response_lines = []
            if self.write_command("AT+CGMI", timeout=2):
                time.sleep(0.3)
                for line in self.response_lines:
                    if line.strip() and line.strip() not in ["OK", "ERROR"]:
                        return line.strip()
        except Exception as e:
            _LOGGER.debug(f"Error getting manufacturer: {e}")
        return None

    def get_model(self):
        """Get model name."""
        try:
            self.response_lines = []
            if self.write_command("AT+CGMM", timeout=2):
                time.sleep(0.3)
                for line in self.response_lines:
                    if line.strip() and line.strip() not in ["OK", "ERROR"]:
                        return line.strip()
        except Exception as e:
            _LOGGER.debug(f"Error getting model: {e}")
        return None

    def get_firmware(self):
        """Get firmware version."""
        try:
            self.response_lines = []
            if self.write_command("AT+CGMR", timeout=2):
                time.sleep(0.3)
                for line in self.response_lines:
                    if line.strip() and line.strip() not in ["OK", "ERROR"]:
                        return line.strip()
        except Exception as e:
            _LOGGER.debug(f"Error getting firmware: {e}")
        return None

    def get_signal_strength(self):
        """Get signal strength - returns rssi and ber."""
        try:
            self.response_lines = []
            if self.write_command("AT+CSQ", timeout=2):
                time.sleep(0.3)
                # Response format: +CSQ: <rssi>,<ber>
                for line in self.response_lines:
                    if "+CSQ:" in line:
                        parts = line.split(":")[1].strip().split(",")
                        if len(parts) >= 2:
                            rssi = int(parts[0].strip())
                            ber = int(parts[1].strip())
                            return {"rssi": rssi, "ber": ber}
        except Exception as e:
            _LOGGER.debug(f"Error getting signal strength: {e}")
        return None

    def get_network_info(self):
        """Get network operator name."""
        try:
            self.response_lines = []
            if self.write_command("AT+COPS?", timeout=2):
                time.sleep(0.3)
                # Response format: +COPS: <mode>,<format>,"<oper>",<act>
                for line in self.response_lines:
                    if "+COPS:" in line:
                        parts = line.split(",")
                        if len(parts) >= 3:
                            operator = parts[2].strip().strip('"')
                            return {"operator": operator}
        except Exception as e:
            _LOGGER.debug(f"Error getting network info: {e}")
        return None

    def get_network_registration(self):
        """Get network registration status including CID and LAC.
        Returns dict with State, NetworkCode, CID, LAC.
        """
        result = {"State": "Unknown", "NetworkCode": None, "CID": None, "LAC": None}

        try:
            # Get registration status with location info
            # AT+CREG=2 enables network registration and location info URC
            # AT+CREG? queries current registration status
            self.response_lines = []
            if self.write_command("AT+CREG?", timeout=2):
                time.sleep(0.3)
                # Response format: +CREG: <n>,<stat>[,<lac>,<ci>[,<AcT>]]
                # stat: 0=not registered, 1=registered home, 2=searching, 3=denied, 4=unknown, 5=registered roaming
                for line in self.response_lines:
                    if "+CREG:" in line:
                        parts = line.split(":")[1].strip().split(",")
                        if len(parts) >= 2:
                            stat = int(parts[1].strip())
                            state_map = {
                                0: "Not Registered",
                                1: "Registered (Home)",
                                2: "Searching",
                                3: "Registration Denied",
                                4: "Unknown",
                                5: "Registered (Roaming)",
                            }
                            result["State"] = state_map.get(stat, "Unknown")

                            # LAC and CID are in hex format
                            if len(parts) >= 4:
                                try:
                                    result["LAC"] = int(parts[2].strip().strip('"'), 16)
                                    result["CID"] = int(parts[3].strip().strip('"'), 16)
                                except (ValueError, IndexError):
                                    pass

            # Get network code (MCC+MNC) in numeric format
            self.response_lines = []
            if self.write_command("AT+COPS?", timeout=2):
                time.sleep(0.3)
                # Response format: +COPS: <mode>,<format>,"<oper>",<act>
                # We need format=2 for numeric code
                for line in self.response_lines:
                    if "+COPS:" in line:
                        parts = line.split(",")
                        if len(parts) >= 3:
                            # Check if already in numeric format
                            network_code = parts[2].strip().strip('"')
                            if network_code.isdigit():
                                result["NetworkCode"] = network_code

            # If we didn't get numeric code, try to query it explicitly
            if not result["NetworkCode"]:
                self.response_lines = []
                if self.write_command(
                    "AT+COPS=3,2", timeout=2
                ):  # Set format to numeric
                    time.sleep(0.3)
                    self.response_lines = []
                    if self.write_command("AT+COPS?", timeout=2):
                        time.sleep(0.3)
                        for line in self.response_lines:
                            if "+COPS:" in line:
                                parts = line.split(",")
                                if len(parts) >= 3:
                                    result["NetworkCode"] = parts[2].strip().strip('"')
                    # Restore format to alphanumeric
                    self.write_command("AT+COPS=3,0", timeout=2)

        except Exception as e:
            _LOGGER.debug(f"Error getting network registration: {e}")

        return result

    def send_sms(self, number, message):
        """Send SMS message."""
        _LOGGER.info(f"Sending SMS to {number}")

        # Set up send command
        self.prompt_received = False
        if not self.write_command(f'AT+CMGS="{number}"'):
            _LOGGER.error("Failed to start SMS send")
            return False

        # Wait for prompt
        timeout = 10
        start = time.time()
        while not self.prompt_received and (time.time() - start) < timeout:
            time.sleep(0.01)

        if not self.prompt_received:
            _LOGGER.error("Did not receive prompt for SMS text")
            return False

        # Send message text with Ctrl-Z terminator
        _LOGGER.debug(f"Sending message text: {message}")
        message_data = message.encode("ascii", errors="ignore") + b"\x1a"
        self.write_data(message_data)

        # Wait for OK
        timeout = 30
        start = time.time()
        self.ok_received = False
        while not self.ok_received and (time.time() - start) < timeout:
            time.sleep(0.01)

        if self.ok_received:
            _LOGGER.info("SMS sent successfully")
            return True
        else:
            _LOGGER.error("SMS send timeout")
            return False

    def read_sms_by_index(self, index):
        """Read a specific SMS by index."""
        try:
            _LOGGER.info(f"Reading SMS at index {index}")

            # Read the SMS
            cmd = f"AT+CMGR={index}"
            self.recording_sms = False
            self.last_sms_text = b""

            if not self.write_command(cmd, timeout=5):
                _LOGGER.warning(
                    f"Failed to read SMS at index {index} - command timeout"
                )
                return None

            # Give time for response
            time.sleep(0.5)

            _LOGGER.debug(
                f"SMS response received, length: {len(self.last_sms_text)} bytes"
            )

            # Parse response - format is:
            # +CMGR: "REC UNREAD","+1234567890","","24/11/18,12:34:56+00"
            # Message text

            if self.last_sms_text:
                response_text = self.last_sms_text.decode("utf-8", errors="ignore")
                _LOGGER.debug(f"SMS response text: {repr(response_text)}")
                lines = response_text.split("\n")
                _LOGGER.debug(f"SMS response has {len(lines)} lines")

                if len(lines) >= 2 and "+CMGR:" in lines[0]:
                    _LOGGER.debug(f"Found +CMGR header: {lines[0]}")
                    # Parse header
                    header_parts = lines[0].split(",")
                    if len(header_parts) >= 2:
                        # Extract phone number (remove quotes)
                        number = header_parts[1].strip().strip('"')
                        # Message text is on subsequent lines
                        message = "\n".join(lines[1:]).strip()
                        try:
                            message = decode_sms_text(
                                parse_cmgr_header(lines[0]), message
                            )
                        except Exception as e:
                            _LOGGER.debug(f"Could not decode SMS text: {e}")

                        # Delete the message
                        self.write_command(f"AT+CMGD={index}", timeout=2)

                        return {"number": number, "message": message, "index": index}
                else:
                    _LOGGER.warning(f"SMS response format unexpected: {lines}")
            else:
                _LOGGER.warning(f"No SMS text captured for index {index}")

            return None

        except Exception as e:
            _LOGGER.error(f"Error reading SMS at index {index}: {e}", exc_info=True)
            return None

    def read_sms(self):
        """Read all SMS messages - simplified to avoid modem hangs."""
        _LOGGER.debug("Checking for SMS messages")

        # Skip SMS reading for now to prevent modem crashes
        # This is a known issue with some modems where AT+CMGL hangs
        # We'll implement SMS reception via unsolicited +CMTI notifications instead
        return []


class SMSRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for SMS sending."""

    service = None  # Will be set to the GSMSMSService instance

    def do_POST(self):
        """Handle POST requests to send SMS."""
        if self.path == "/send_sms":
            try:
                content_length = int(self.headers["Content-Length"])
                post_data = self.rfile.read(content_length)
                data = json.loads(post_data.decode("utf-8"))

                number = data.get("number")
                message = data.get("message")

                if not number or not message:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error": "Missing number or message"}')
                    return

                _LOGGER.info(f"HTTP API: Received SMS request to {number}")
                if self.service and self.service.modem:
                    self.service.send_sms_message(number, message)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status": "sent"}')
                else:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error": "Modem not ready"}')

            except Exception as e:
                _LOGGER.error(f"HTTP API error: {e}", exc_info=True)
                self.send_response(500)
                self.end_headers()
                self.wfile.write(f'{{"error": "{str(e)}"}}'.encode())
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        """Suppress default HTTP logging."""
        pass


class GSMSMSService:
    """Service that manages GSM SMS operations and Home Assistant integration."""

    def __init__(self, device_path, baud_speed=115200, scan_interval=30):
        """Initialize the GSM SMS service."""
        self.device_path = device_path
        self.device = device_path  # Alias for compatibility
        self.baud_speed = baud_speed
        self.scan_interval = scan_interval
        self.modem = None
        self.connected = False
        self.signal_strength = None

        # Device information
        self.imei = None
        self.manufacturer = None
        self.model = None
        self.firmware = None

        # Home Assistant API configuration
        self.ha_url = "http://supervisor/core/api"
        self.ha_token = os.environ.get("SUPERVISOR_TOKEN", "")
        self.ha_headers = {
            "Authorization": f"Bearer {self.ha_token}",
            "Content-Type": "application/json",
        }
        self.headers = self.ha_headers  # Alias for compatibility

        # Service registration status
        self.service_registered = False

        # HTTP server for API
        self.http_server = None
        self.http_thread = None

        _LOGGER.info(
            f"Initialized with device: {self.device_path}, baud: {self.baud_speed}"
        )

    def connect(self):
        """Connect to the GSM modem."""
        try:
            self.modem = GSMModem(self.device, self.baud_speed)

            if not self.modem.open():
                raise Exception("Failed to open modem")

            # Initialize modem
            self.modem.init_modem()

            # Get device information
            _LOGGER.info("Getting device information...")
            self.imei = self.modem.get_imei()
            self.manufacturer = self.modem.get_manufacturer()
            self.model = self.modem.get_model()
            self.firmware = self.modem.get_firmware()

            _LOGGER.info(
                f"Device Info - IMEI: {self.imei}, Manufacturer: {self.manufacturer}, Model: {self.model}, Firmware: {self.firmware}"
            )

            # Get signal strength
            self.signal_strength = self.modem.get_signal_strength()

            self.connected = True
            _LOGGER.info("Successfully connected to modem")

            # Update HA sensor
            self.update_sensor(
                "connected",
                {
                    "signal_strength": self.signal_strength,
                },
            )

            return True

        except Exception as e:
            _LOGGER.error(f"Failed to connect to modem: {e}")
            self.connected = False
            self.update_sensor("disconnected", {"error": str(e)})
            return False

    def disconnect(self):
        """Disconnect from the modem."""
        if self.modem:
            self.modem.close()
        self.connected = False
        _LOGGER.info("Disconnected from modem")

    def rssi_to_dbm(self, rssi):
        """Convert RSSI to dBm."""
        if rssi == 99:
            return None  # Unknown
        return -113 + (rssi * 2)

    def rssi_to_percent(self, rssi):
        """Convert RSSI to percentage."""
        if rssi == 99:
            return None  # Unknown
        # RSSI ranges from 0 to 31
        return round((rssi / 31) * 100)

    def ber_to_percent(self, ber):
        """Convert BER to percentage.
        Note: BER is RXQUAL value (0-7) where lower is better.
        0 = BER < 0.2%
        1 = 0.2% < BER < 0.4%
        2 = 0.4% < BER < 0.8%
        3 = 0.8% < BER < 1.6%
        4 = 1.6% < BER < 3.2%
        5 = 3.2% < BER < 6.4%
        6 = 6.4% < BER < 12.8%
        7 = BER > 12.8%
        99 = Unknown/Not detectable
        """
        # Return the raw RXQUAL value (0-7) or 99 for unknown
        # The "percentage" unit in HACS is somewhat misleading - it's actually just the RXQUAL index
        return ber

    def create_sensor(
        self,
        entity_id,
        state,
        attributes=None,
        device_class=None,
        unit=None,
        icon=None,
        friendly_name=None,
    ):
        """Create or update a sensor entity."""
        try:
            data = {
                "state": state,
                "attributes": attributes or {},
            }

            # Add unique_id based on entity_id for UI management
            # Extract sensor key from entity_id (e.g., "signal_strength" from "sensor.gsm_123_signal_strength")
            sensor_key = entity_id.split(".")[-1]
            data["attributes"]["unique_id"] = (
                f"gsm_{self.imei}_{sensor_key.replace(f'{self.imei}_', '')}"
                if self.imei
                else sensor_key
            )

            # Add friendly name with common prefix for easy identification
            if friendly_name:
                data["attributes"][
                    "friendly_name"
                ] = f"Legacy GSM Modem Add-on {friendly_name}"

            # Add device info if we have IMEI
            if self.imei:
                data["attributes"]["device"] = {
                    "identifiers": [["legacy_gsm_sms", self.imei]],
                    "name": "Legacy GSM Modem Add-on",
                    "manufacturer": self.manufacturer,
                    "model": self.model,
                    "sw_version": self.firmware,
                }

            # Add device class and unit if provided
            if device_class:
                data["attributes"]["device_class"] = device_class
            if unit:
                data["attributes"]["unit_of_measurement"] = unit
            if icon:
                data["attributes"]["icon"] = icon

            url = f"{self.ha_url}/states/{entity_id}"
            response = requests.post(url, headers=self.headers, json=data, timeout=5)

            if response.status_code not in [200, 201]:
                _LOGGER.debug(
                    f"Failed to update sensor {entity_id}: {response.status_code}"
                )

        except Exception as e:
            _LOGGER.debug(f"Could not update sensor {entity_id}: {e}")

    def update_all_sensors(self):
        """Update all sensor entities."""
        if not self.connected or not self.modem:
            return

        # Get current signal strength
        signal_data = self.modem.get_signal_strength()
        network_data = self.modem.get_network_info()
        network_reg = self.modem.get_network_registration()

        # Signal strength sensors
        if signal_data:
            rssi = signal_data.get("rssi", 99)
            ber = signal_data.get("ber", 99)

            # Signal strength in dBm (matches HACS SignalStrength)
            signal_dbm = self.rssi_to_dbm(rssi)
            if signal_dbm is not None:
                self.create_sensor(
                    f"sensor.gsm_{self.imei}_signal_strength",
                    signal_dbm,
                    {"rssi": rssi},
                    device_class="signal_strength",
                    unit="dBm",
                    icon="mdi:signal",
                    friendly_name="Signal Strength",
                )

            # Signal percent (matches HACS SignalPercent)
            signal_percent = self.rssi_to_percent(rssi)
            if signal_percent is not None:
                self.create_sensor(
                    f"sensor.gsm_{self.imei}_signal_percent",
                    signal_percent,
                    {"rssi": rssi},
                    unit="%",
                    icon="mdi:signal",
                    friendly_name="Signal Percent",
                )

            # Bit error rate (matches HACS BitErrorRate)
            ber_percent = self.ber_to_percent(ber)
            # Show "unknown" instead of 99 to avoid confusion
            ber_state = "unknown" if ber == 99 else ber_percent
            self.create_sensor(
                f"sensor.gsm_{self.imei}_bit_error_rate",
                ber_state,
                {
                    "raw_ber": ber,
                    "note": "0-7 = RXQUAL (lower is better), 99 = not detectable",
                },
                unit="%" if ber != 99 else None,
                icon="mdi:alert-circle",
                friendly_name="Bit Error Rate",
            )

        # Network name (matches HACS NetworkName)
        if network_data:
            operator = network_data.get("operator", "Unknown")
            self.create_sensor(
                f"sensor.gsm_{self.imei}_network_name",
                operator,
                {},
                icon="mdi:network",
                friendly_name="Network Name",
            )

        # Network registration sensors
        if network_reg:
            # State (matches HACS State)
            state = network_reg.get("State", "Unknown")
            self.create_sensor(
                f"sensor.gsm_{self.imei}_state",
                state,
                {
                    "imei": self.imei,
                    "manufacturer": self.manufacturer,
                    "model": self.model,
                    "firmware": self.firmware,
                },
                icon=(
                    "mdi:cellphone-check"
                    if "Registered" in state
                    else "mdi:cellphone-off"
                ),
                friendly_name="State",
            )

            # Network code (matches HACS NetworkCode)
            network_code = network_reg.get("NetworkCode")
            if network_code:
                self.create_sensor(
                    f"sensor.gsm_{self.imei}_network_code",
                    network_code,
                    {},
                    icon="mdi:network",
                    friendly_name="Network Code",
                )

            # CID - Cell ID (matches HACS CID)
            cid = network_reg.get("CID")
            if cid is not None:
                self.create_sensor(
                    f"sensor.gsm_{self.imei}_cid",
                    cid,
                    {},
                    icon="mdi:radio-tower",
                    friendly_name="CID",
                )

            # LAC - Location Area Code (matches HACS LAC)
            lac = network_reg.get("LAC")
            if lac is not None:
                self.create_sensor(
                    f"sensor.gsm_{self.imei}_lac",
                    lac,
                    {},
                    icon="mdi:map-marker",
                    friendly_name="LAC",
                )

    def update_sensor(self, state, attributes=None):
        """Update Home Assistant sensor (legacy single sensor)."""
        try:
            data = {
                "state": state,
                "attributes": attributes or {},
            }

            # Use state API - correct URL format
            url = f"{self.ha_url}/states/sensor.gsm_modem_status"
            response = requests.post(url, headers=self.headers, json=data, timeout=5)

            if response.status_code not in [200, 201]:
                _LOGGER.warning(f"Failed to update sensor: {response.status_code}")

        except Exception as e:
            _LOGGER.debug(f"Could not update sensor: {e}")

    def fire_event(self, event_type, event_data):
        """Fire a Home Assistant event."""
        try:
            url = f"{self.ha_url}/events/{event_type}"
            response = requests.post(
                url, headers=self.headers, json=event_data, timeout=5
            )

            if response.status_code not in [200, 201]:
                _LOGGER.warning(f"Failed to fire event: {response.status_code}")

        except Exception as e:
            _LOGGER.debug(f"Could not fire event: {e}")

    def send_sms_message(self, number, message):
        """Send an SMS message via the modem."""
        if not self.connected or not self.modem:
            _LOGGER.error("Cannot send SMS - modem not connected")
            return False

        try:
            result = self.modem.send_sms(number, message)
            if result:
                # Fire success event
                self.fire_event(
                    "legacy_gsm_sms_sent",
                    {
                        "recipient": number,
                        "message": message,
                        "timestamp": datetime.now().isoformat(),
                        "status": "success",
                    },
                )
            return result
        except Exception as e:
            _LOGGER.error(f"Error sending SMS: {e}")
            self.fire_event(
                "legacy_gsm_sms_sent",
                {
                    "recipient": number,
                    "message": message,
                    "timestamp": datetime.now().isoformat(),
                    "status": "failed",
                    "error": str(e),
                },
            )
            return False

    def check_sms(self):
        """Check for new SMS messages."""
        if not self.connected or not self.modem:
            return

        try:
            messages = self.modem.read_sms()

            for msg in messages:
                _LOGGER.info(f"Received SMS from {msg['Number']}: {msg['Text']}")

                # Fire event
                self.fire_event(
                    "legacy_gsm_sms_received",
                    {
                        "sender": msg["Number"],
                        "message": msg["Text"],
                        "timestamp": datetime.now().isoformat(),
                    },
                )

        except Exception as e:
            _LOGGER.error(f"Error checking SMS: {e}")

    def register_service(self):
        """Display service setup instructions."""
        try:
            _LOGGER.info("=" * 60)
            _LOGGER.info("SMS Sending Service")
            _LOGGER.info("=" * 60)
            _LOGGER.info("")
            _LOGGER.info("Add this to your configuration.yaml:")
            _LOGGER.info("")
            _LOGGER.info("shell_command:")
            _LOGGER.info("  send_sms: >")
            _LOGGER.info(
                '    echo \'{"action":"send_sms","number":"{{ number }}","message":"{{ message }}"}\' > /share/gsm_sms_queue.json'
            )
            _LOGGER.info("")
            _LOGGER.info("Then reload shell_command and use in automations:")
            _LOGGER.info("")
            _LOGGER.info("  service: shell_command.send_sms")
            _LOGGER.info("  data:")
            _LOGGER.info("    number: '+1234567890'")
            _LOGGER.info("    message: 'Your message here'")
            _LOGGER.info("")
            _LOGGER.info("Note: /config/share is accessible as /share in the addon")
            _LOGGER.info("=" * 60)

            self.service_registered = True
            return True

        except Exception as e:
            _LOGGER.error(f"Error displaying instructions: {e}")
            return False

    def check_for_events(self):
        """Check for SMS send requests via file queue."""
        # Use file-based queue as primary method since event polling doesn't work in addons
        self.check_queue_fallback()

    def check_queue_fallback(self):
        """Fallback: Check file-based queue for SMS send requests."""
        # Use /share which is accessible from both HA and the addon
        queue_file = "/share/gsm_sms_queue.json"

        try:
            if os.path.exists(queue_file):
                with open(queue_file, "r") as f:
                    command = json.load(f)

                # Remove the file immediately
                os.remove(queue_file)

                if command.get("action") == "send_sms":
                    number = command.get("number")
                    message = command.get("message")

                    if number and message:
                        _LOGGER.info(f"Processing queued SMS send request to {number}")
                        self.send_sms_message(number, message)
                    else:
                        _LOGGER.warning(
                            "Invalid SMS command - missing number or message"
                        )

        except json.JSONDecodeError:
            _LOGGER.error(f"Invalid JSON in queue file")
            try:
                os.remove(queue_file)
            except:
                pass
        except Exception as e:
            _LOGGER.debug(f"Error checking queue: {e}")

    def start_http_server(self):
        """Start HTTP server for API endpoint."""
        try:
            SMSRequestHandler.service = self
            self.http_server = HTTPServer(("0.0.0.0", 8099), SMSRequestHandler)
            self.http_thread = Thread(
                target=self.http_server.serve_forever, daemon=True
            )
            self.http_thread.start()
            _LOGGER.info("HTTP API server started on port 8099")
            _LOGGER.info("=" * 60)
            _LOGGER.info("REST API Endpoint:")
            _LOGGER.info("POST http://<addon-ip>:8099/send_sms")
            _LOGGER.info('Body: {"number": "+1234567890", "message": "Your message"}')
            _LOGGER.info("=" * 60)
        except Exception as e:
            _LOGGER.error(f"Failed to start HTTP server: {e}", exc_info=True)

    def run(self):
        """Run the service main loop."""
        _LOGGER.info("GSM SMS Service starting...")

        # Connect with retries
        max_retries = 5
        retry_count = 0

        while retry_count < max_retries:
            if self.connect():
                break

            retry_count += 1
            if retry_count < max_retries:
                _LOGGER.warning(
                    f"Connection attempt {retry_count}/{max_retries} failed, retrying in 10 seconds..."
                )
                time.sleep(10)

        if not self.connected:
            _LOGGER.error("Failed to connect to modem after all retries. Exiting.")
            return

        # Create initial sensors
        _LOGGER.info("Creating sensor entities...")
        self.update_all_sensors()

        # Start HTTP API server
        self.start_http_server()

        # Main loop
        _LOGGER.info(
            f"Entering main loop (scanning every {self.scan_interval} seconds)"
        )

        try:
            last_check = 0
            while True:
                current_time = time.time()

                # Check for events and queue (fast check every second)
                self.check_for_events()

                # Process incoming SMS notifications from +CMTI
                while self.modem.pending_sms:
                    sms_index = self.modem.pending_sms.pop(0)
                    _LOGGER.info(f"Processing incoming SMS at index {sms_index}")
                    sms_data = self.modem.read_sms_by_index(sms_index)
                    if sms_data:
                        _LOGGER.info(
                            f"Received SMS from {sms_data['number']}: {sms_data['message']}"
                        )
                        # Fire Home Assistant event
                        event_data = {
                            "phone": sms_data["number"],
                            "message": sms_data["message"],
                            "date": datetime.now().isoformat(),
                        }
                        self.fire_event("legacy_gsm_sms_received", event_data)

                # Check for incoming SMS (slower, based on scan_interval)
                if current_time - last_check >= self.scan_interval:
                    self.check_sms()

                    # Update all sensors
                    self.update_all_sensors()

                    last_check = current_time

                # Sleep briefly
                time.sleep(1)

        except KeyboardInterrupt:
            _LOGGER.info("Service interrupted by user")
        except Exception as e:
            _LOGGER.error(f"Fatal error in main loop: {e}")
        finally:
            self.disconnect()


if __name__ == "__main__":
    # Get configuration from environment variables
    device = os.environ.get("DEVICE", "/dev/ttyUSB0")
    baud_speed = (
        int(os.environ.get("BAUD_SPEED", "115200"))
        if os.environ.get("BAUD_SPEED", "0") != "0"
        else 115200
    )
    scan_interval = int(os.environ.get("SCAN_INTERVAL", "30"))

    _LOGGER.info(
        f"Starting GSM SMS Service with device={device}, baud={baud_speed}, interval={scan_interval}"
    )

    service = GSMSMSService(device, baud_speed, scan_interval)
    service.run()
