# Imagen de la tool. Sin dependencias externas: sólo stdlib.
# El código se copia a /opt/tool y el contenedor corre como usuario sin privilegios.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /opt/tool
COPY main.py config.json /opt/tool/
# COPY conserva los permisos del origen: se fuerza lectura para el usuario sin privilegios.
RUN chmod 644 /opt/tool/main.py /opt/tool/config.json

# nobody:nogroup. El sandbox además monta rootfs read-only.
USER 65534:65534

CMD ["python", "/opt/tool/main.py"]
