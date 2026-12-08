# Instalar runsc (gVisor) y Kata en Fedora 43

Docker trae **sólo runc**. gVisor y Kata son instalaciones aparte: cada una agrega
un runtime nuevo al daemon y después se elige por contenedor con `--runtime`.

El laboratorio funciona igual sin ellas: `bench` avisa cuáles faltan y saltea esos
runtimes. Se pueden sumar de a una.

---

## 1. gVisor (`runsc`)

Requiere Linux 5.6+ (Fedora 43 sobra) y `zstd`.

```bash
sudo dnf install -y zstd wget
```

Instalación oficial (tarball multiarchivo, la que recomienda el proyecto desde 2026):

```bash
set -e
ARCH=$(uname -m)
URL=https://storage.googleapis.com/gvisor/releases/release/latest/${ARCH}
wget ${URL}/gvisor.tar.zstd ${URL}/gvisor.tar.zstd.sha512
sha512sum -c gvisor.tar.zstd.sha512
sudo tar --zstd -xf gvisor.tar.zstd -C /usr/local/bin
rm -f gvisor.tar.zstd gvisor.tar.zstd.sha512
```

`runsc install` registra el runtime en la configuración de Docker:

```bash
sudo /usr/local/bin/runsc install
sudo systemctl reload docker
docker run --rm --runtime=runsc hello-world
```

Si ya existía un `/etc/docker/daemon.json`, revisalo después: `runsc install` lo
edita y no querés que se pierdan otros runtimes registrados.

> El tarball incluye `runsc`, el shim de containerd y un directorio `gvisor-bin/`
> que tiene que quedar al lado del binario. No muevas sólo `runsc`.

Plataforma: gVisor elige `systrap` por defecto y cae a `ptrace` si no puede. Para
el informe conviene fijarla y anotarla, porque cambia los números:

```bash
cat /usr/local/bin/runsc-platform 2>/dev/null || true
# o al correr: docker run --runtime=runsc --annotation runsc.io/platform=systrap ...
```

---

## 2. Kata Containers

Necesita **KVM** (`ls -l /dev/kvm`) y virtualización habilitada en BIOS. Hay dos
caminos; conviene probar el primero porque es mucho más liviano.

### Opción A — paquete de Fedora (rápido)

Fedora empaqueta Kata 3.x con `kata-runtime`:

```bash
sudo dnf install -y kata-containers qemu-kvm
sudo kata-runtime --version
sudo kata-runtime check          # dice qué falta (kernel, imagen, virtiofsd)
```

Si `kata-runtime check` se queja de que falta el kernel o la imagen del guest, ese
paquete no los trae y hay que ir a la opción B.

### Opción B — tarball estático oficial (autocontenido)

Trae runtime, QEMU, kernel e imagen del guest: no depende de nada del sistema, a
cambio de ~1 GB comprimido y ~4 GB extraídos.

```bash
VER=4.3.1
curl -LO https://github.com/kata-containers/kata-containers/releases/download/${VER}/kata-static-${VER}-amd64.tar.zst
sudo tar --zstd -xf kata-static-${VER}-amd64.tar.zst -C /
# queda instalado en /opt/kata
sudo /opt/kata/bin/kata-runtime --version
```

### Registrar el runtime en Docker

Con cualquiera de las dos opciones, agregá la entrada en `/etc/docker/daemon.json`
(la ruta es `/opt/kata/bin/kata-runtime` si usaste la opción B):

```json
{
  "runtimes": {
    "kata-runtime": {
      "path": "/usr/bin/kata-runtime"
    }
  }
}
```

```bash
sudo systemctl reload docker
docker info --format '{{json .Runtimes}}'
docker run --rm --runtime=kata-runtime python:3.11-slim python -V
```

---

## 3. Verificar que el laboratorio los ve

```bash
python -m agent.cli doctor
```

Tiene que listar `runc`, `runsc` y `kata` como registrados. Después, una corrida
corta de humo con los tres:

```bash
python -m agent.cli bench --runtimes runc,runsc,kata --cases 3 --reps 1 --phase cold
```

---

## 4. SELinux (Fedora lo tiene enforcing)

- Los volúmenes que monta el agente ya llevan `:z`, así que la tool puede escribir
  en `out/` y `logs/`.
- Kata puede necesitar `--security-opt label=disable` para arrancar. Si lo usás,
  **usalo también con runc y runsc**: si no, además de comparar runtimes estarías
  comparando configuraciones de seguridad distintas, y eso invalida la comparativa.

---

## 5. Fallas típicas

| Síntoma | Causa |
|---|---|
| `--runtime=runsc` no existe | falta `sudo runsc install` o no se recargó Docker |
| Kata: `failed to get SELinux KVM label` | SELinux; ver sección 4 |
| Kata no arranca y `/dev/kvm` no existe | virtualización deshabilitada en BIOS o falta `kvm_intel` |
| Kata: error de kernel o rootfs | el paquete no trae guest; usar el tarball estático |
| gVisor: `operation not permitted` en algún syscall | el programa usa una syscall que el Sentry no implementa; con Python y stdlib no pasa |
| El contenedor arranca pero la tool no escribe | permisos de `out/` y `logs/` (deben ser 0777; el agente los crea así) |
