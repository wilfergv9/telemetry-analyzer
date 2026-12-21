# Roadmap técnico — telemetry-analyzer

> Estado técnico y hoja de ruta de `telemetry-analyzer` (`telemetry_engine` `0.2.0`, `rules_version: "1.4"`, contrato de configuración `v0.4`). Última actualización: 2026-12-21.

## 1. Propósito y diferenciador

**`telemetry-analyzer`** es una herramienta de código abierto (licencia [MIT](LICENSE)) para recopilar, sincronizar, persistir, analizar, visualizar y comparar telemetría de videojuegos y hardware en Linux.

- No compite con overlays en tiempo real como **MangoHud** o **CoolerControl**: MangoHud actúa como fuente de frametime (`frames.csv`) mientras que este proyecto aporta el **registro histórico por sesión, el análisis diagnóstico calibrado y la comparación controlada entre ejecuciones**.
- Enfoque **Linux primero** aprovechando interfaces estándar (`/proc`, `/sys`, `hwmon`, DRM/EDID, NVML vía `dlopen`). Portabilidad a Windows prevista solo a futuro detrás de las mismas abstracciones.

---

## 2. Principios técnicos y criterios de no-complejidad

- **No introducir complejidad sin necesidad demostrada:** sin daemon propio, colas lock-free, base de datos SQLite ni capa Vulkan propia hasta que las mediciones o el volumen de sesiones lo justifiquen.
- **Integridad de datos (`N/D` explícito):** nunca inventar métricas faltantes ni tratar celdas vacías como cero; las ausencias cortan las ventanas de diagnóstico.
- **Diagnósticos como hipótesis:** toda regla expresa una hipótesis con nivel de confianza (`low`, `medium`, `info`), evidencia verificable y salvedades. Una correlación no implica causalidad.
- **Separación captura / análisis:** el motor C++20 recolecta y persiste con mínimo costo durante la sesión; el análisis estadístico, los reportes y la comparación se ejecutan en Python 3 (stdlib) a posteriori.
- **Bajo impacto medido:** sin invocar herramientas externas en bucle (p. ej. `nvidia-smi`), descriptores reutilizados (`seekg(0)`), NVML cargado dinámicamente vía `dlopen`, auto-medición CPU/RSS (`getrusage` + `/proc/self/status`) y registro de latencia de escritura CSV (`WriteTimingStats`).

---

## 3. Tregua de código activa (hasta cerrar `v3`)

Se mantiene una **congelación de nuevas funcionalidades, columnas del esquema y versiones de reglas** hasta ejecutar y analizar la corrida experimental contrabalanceada **`A-B-B-A` (`v3`)**:

- Esquema congelado en **`17` columnas** de `samples.csv` (`schema_version: 1`, resolución estricta por nombre de cabecera).
- Diagnóstico congelado en **`rules_version: "1.4"`** (`R1`–`R7`).
- **Alcance de `v3`:**
  1. Medir el overhead de `telemetry_engine` con cancelación de deriva lineal (`A-B-B-A`, `4` pares, `8` rondas).
  2. Auditar deriva térmica no lineal y posibles huecos o ráfagas `< 5 ms`.
  3. Verificar el comportamiento de `R6` y `R7` en sesión real (evidencia de ausencia de falsos positivos; la validación de verdaderos positivos requiere escenarios de estrés dedicados posteriores a `v3`).

---

## 4. Arquitectura y estado vigente

```text
Detección / Wrapper → Collectors (C++20) → Persistencia por sesión → Analizador (Python) → Reportes / Comparación
(PID o árbol)         (CPU, RAM/swap,      (samples.csv 17 cols,     (diagnostics v1.4,     (JSON, Markdown, PNG,
                       GPU NVML/sysfs,      metadata.json,            config_profile v0.4,   HTML interactivo
                       frames MangoHud)     events.csv, tags.json)    comparison)            autocontenido offline)
```

**Estructura del repositorio**

```text
telemetry-analyzer/
├── include/core/   # Cabeceras C++20 (monitores, TelemetryEngine, CsvSessionWriter, ProcessLauncher, SessionMetadata)
├── src/core/       # Implementaciones C++20 y src/main.cpp
├── tools/          # Análisis, diagnóstico, config_profile v0.4, import_mangohud, html_report, html_comparison, experiment_schedule, package_control, run_overhead.sh
├── tests/          # Pruebas unitarias Python (unittest) y C++ (tests/cpp/, CTest)
└── docs/           # diagnostics.md, cross-session.md, overhead_experiment.md
```

**Decisiones tecnológicas vigentes**

| Componente | Estado actual |
| --- | --- |
| Plataforma | Linux (`x86_64`) |
| Captura | C++20 (`telemetry_engine` `0.2.0`, `-Wall -Wextra -Wpedantic`), muestreo cada `250 ms` con `steady_clock` |
| Análisis y reportes | Python 3 (stdlib); `matplotlib` opcional solo en `plot_session.py` |
| Almacenamiento | Carpeta por sesión (`samples.csv`, `metadata.json`, `events.csv`, `tags.json`, `frames.csv` opcional) |
| Fuente de frametimes | Logs de MangoHud importados con `tools/import_mangohud.py` (saneamiento de outliers y advertencia `< 5 ms`) |
| Salidas | JSON, Markdown (`analysis.*`, `_comparisons/*`), PNG e HTML interactivo autocontenido offline |
| Licencia | MIT ([LICENSE](LICENSE)) |

**Capacidades implementadas**

- **CPU, memoria y sensores:** `/proc/stat` (uso agregado y `cpu_max_core_percent` global), `/proc/meminfo` (RAM + `swap_used_mb` y `swap_used_percent`), temperaturas `hwmon` (`coretemp` verificado en Intel físico; `k10temp`/`zenpower` validados con pruebas sintéticas).
- **GPU multi-fabricante (`IGpuMonitor`):** `NvidiaGpuMonitor` vía NVML (`dlopen`, uso, temperatura, VRAM `_v2`, potencia, `gpu_clock_mhz`, `gpu_throttle_reasons`) y `SysfsGpuMonitor` vía DRM/`sysfs` (`amdgpu` y `i915`/`xe` con residencia no-idle RC6; `i915` verificado en hardware Intel físico, `amdgpu`/`xe` validados con pruebas sintéticas).
- **Metadatos de sistema y pantalla:** `system.swap_total_mb` y `system.display` (`connector`, `resolution`, `max_refresh_hz`) leídos de `/sys/class/drm/card*-*` y bloques EDID/DisplayID con verificación de límites y pruebas de buffers truncados/corruptos.
- **Modo wrapper y árbol de procesos:** `telemetry_engine [--sessions-dir DIR] -- <command> [args...]` con `PR_SET_CHILD_SUBREAPER`, `setpgid`, reenvío de `SIGINT`/`SIGTERM`, `exit_code`/`exit_signal`, `primary_process_name`/`peak_process_count` y `--track-tree` opcional en modo attach.
- **Diagnóstico (`rules_version: "1.4"`):** `R1` (GPU saturada), `R2` (presión VRAM), `R3a`/`R3b` (temperaturas CPU/GPU con corroboración NVML `0x20`/`0x40`), `R4` (crecimiento RSS con chequeo de estabilización en 3 tramos), `R5` (contexto pre-salida), `R6` (saturación monohilo global con margen de GPU) y `R7` (presión RAM del sistema corroborada con crecimiento de swap `>= 64 MB` o degradación de frames).
- **Contrato de configuración `v0.4` y comparación:** separación `status` (`detected`/`inferred`/`manual`/`unknown`) y `source`, arquitectura `GameConfigParser` + `ParserRegistry` en Python, `file_hashes` fuera de `ConfigFingerprint`, `context_status` responsable (`identical`/`indeterminate`/`different`), `layer_conflicts`, advertencias de contexto térmico, `--game`, par explícito y `--baseline` (`min_max`/`median_mad`). Ver [docs/cross-session.md](docs/cross-session.md).
- **Visualización y experimentación:** `tools/html_report.py` (sombreado de huecos, procedencia, toggles por serie, exportación PNG, carriles NVML), `tools/html_comparison.py`, `tools/experiment_schedule.py` (`A-B-B-A`, `B-A-A-B`, `A-B-A-B`) y `tools/run_overhead.sh` (`--mode overhead|ab`, `--cooldown`, `--dry-run`). Resultados de overhead `v2` en [docs/overhead_experiment.md](docs/overhead_experiment.md).
- **Fiabilidad del motor:** `isRunning()` atómico (`std::atomic<bool>`), `WriteTimingStats` y `engine_self_overhead` persistidos en `metadata.json`.

---

## 5. Pendientes posteriores a `v3` (post-tregua)

- [ ] Validación en juego real y calibración de `R6` y `R7`, incluyendo escenarios de estrés dedicados para verdaderos positivos.
- [ ] Validación en hardware físico AMD Radeon (`amdgpu`, `k10temp`/`zenpower`) e Intel Arc (`xe`, VRAM y `hwmon`).
- [ ] Ejecución de la suite C++ con `ASan`/`UBSan` en un entorno con bibliotecas de sanitizers disponibles (en particular para el parser binario EDID/DisplayID).
- [ ] Frecuencias y throttling de CPU por núcleo, y atribución de CPU por hilo del proceso monitoreado.
- [ ] Evaluación medida de `fsync` periódico (1–2 s) frente a latencia de escritura.
- [ ] Captura opcional de flags de lanzamiento sanitizados y parsers adicionales bajo `GameConfigParser`/`ParserRegistry` (`v0.4`).
- [ ] Correlación de eventos avanzados del sistema ante crasheos (`coredumpctl`, `journalctl`, `dmesg`, OOM killer).
- [ ] Evaluar indexación opcional en SQLite únicamente si el volumen de sesiones en disco lo justifica.

---

## 6. Extensiones opcionales a futuro y fuera de alcance

**Opcional / futuro**

- Capa Vulkan propia mínima (`x86_64`, sin overlay, interceptando `vkQueuePresentKHR` hacia `frames.csv`), validada primero en `vkcube` y contrastada contra MangoHud, evaluando compatibilidad con anti-cheat.
- Exportación compacta y asistencia opcional por API de IA externa (con clave del usuario y saneamiento explícito de rutas/identificadores).
- Backends para Windows detrás de las mismas interfaces (`IGpuMonitor`, etc.) manteniendo el mismo formato de sesión.

**Fuera de alcance**

- Telemetría interna de engine o de juego cerrado (plugins/mods específicos por motor).
- Drivers o código en espacio de kernel.
- Recolección indiscriminada de todas las métricas del sistema (mayor muestreo implica mayor overhead).

---

## 7. Riesgos técnicos y mitigaciones

| Riesgo | Mitigación |
| --- | --- |
| Overhead del propio monitor | Medición empírica A/B contrabalanceada (`v2`/`v3`), NVML directo, `steady_clock` de `250 ms`, auto-medición CPU/RSS y `WriteTimingStats` |
| Deriva térmica no lineal en portátiles | Orden `A-B-B-A`, enfriamiento fijo entre rondas y auditoría de temperaturas iniciales por ronda |
| Heterogeneidad de hardware y drivers | Interfaces desacopladas (`IGpuMonitor`), `N/D` explícito y documentación honesta entre rutas validadas en hardware real vs. sintéticas |
| Anti-cheat ante inyección de capas | Sin capa propia inyectada; ingesta externa mediante MangoHud |
| Falsos positivos/negativos en `R6`/`R7` | Alcance global explícito en `diagnostics.md`, confianza `low` por defecto sin corroboración y calibración pendiente con datos reales |
| Fuga de rutas locales en exportaciones | Sin rutas personales ni usuario en esquemas normalizados; validación de identificadores relativos en `config_profile.py` |
