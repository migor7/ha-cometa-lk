"""Constants for the КОМЕТА (lk.cometa.ru) integration."""

from datetime import timedelta

DOMAIN = "cometa_lk"

BASE_URL = "https://lk.cometa.ru"
LOGIN_PATH = "/login/"
DEVICES_PATH = "/user/devices/my/"

CONF_DEVICE_IDS = "device_ids"
CONF_DEVICE_ID = "device_id"

# Meters connected through current transformers (e.g. the common meter of a
# substation): the cabinet publishes the register readings without the ratio,
# but consumption WITH it. The ratio lets both be shown in the same units.
CONF_CT_RATIO = "ct_ratio"
CONF_CT_PRIMARY = "ct_primary"  # True: readings x ratio (real kWh), False: as on the meter

# The meter reports half-hour data with a delay and power quality hourly,
# so polling more often than this gives nothing and only loads the site.
UPDATE_INTERVAL = timedelta(minutes=30)

