# Upstream bridge image: Python 3.12, paho-mqtt, esptool, tzdata and the
# pre-built ESP32-C5 firmware in /app/firmware. Pinned by digest so the add-on
# only changes when you choose to update it (see DOCS.md, "Updating").
FROM ghcr.io/simondo/unsure-hub@sha256:bead8b4a457d4ce22c4ca20435bf612867d0dc601043268afb0dba0c64d6b317

COPY run.py /run.py
COPY bridge_ext.py /bridge_ext.py
ENTRYPOINT ["python3", "-u", "/run.py"]

LABEL io.hass.type="addon" io.hass.name="SureFlap Local Bridge"
