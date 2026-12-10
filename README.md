# 🎙️ Bot de Transcripción de Audios con Telegram + Groq

**Status:** ✅ Listo para Producción  
**Última Actualización:** 2026-08-26

---

## 🚀 Descripción

Bot de Telegram que:
- 🎙️ Transcribe notas de voz, audios y video notas
- 🤖 Genera resúmenes automáticos con IA (Groq, modelo configurable)
- ⚡ Procesa audios largos dividiéndolos en chunks con ffmpeg
- ✨ Valida API y archivos al iniciar
- 📱 UX mejorada con mensajes informativos

---

## 📋 Requisitos

- **Python 3.10+**
- **ffmpeg** (requerido para audios > 6 min)
- **Cuentas:**
  - Telegram: Token de [@BotFather](https://t.me/botfather)
  - Groq: Clave API en [console.groq.com](https://console.groq.com)
- **Hosting:** Render, Heroku, VPS, o servidor local

---

## 🎯 Características

| Característica | Detalles |
|---|---|
| **Transcripción** | Whisper-large-v3 (Groq) |
| **Resúmenes** | Groq, modelo configurable con `SUMMARY_MODEL` |
| **Idioma** | Español (configurable) |
| **Audios largos** | Automático chunking con ffmpeg |
| **Validaciones** | API al startup + archivo descargado |
| **Mensajes** | Informativos con emojis + progreso |
| **Errores** | Específicos y útiles |
| **Webhook** | Compatible con Render, Heroku, etc. |
| **Bot API Local** | Soporte opcional |

---

## 📁 Estructura Modular

```
config.py          ← Constantes centralizadas
utils.py           ← Validación + helpers
formatter.py       ← Formateo de texto
transcriber.py     ← Transcripción (Whisper)
summarizer.py      ← Resúmenes (llama)
handlers.py        ← Handlers de Telegram
main.py            ← Punto de entrada
```

Ver [ARCHITECTURE.md](ARCHITECTURE.md) para detalles completos.

---

## Resúmenes y audios largos

El resumen adapta el número de puntos y su detalle a la información y los temas
de la transcripción, no solo a los minutos de audio. Los puntos pueden tener
varias frases; el formateador no elimina palabras al superar una longitud fija.
También conserva las preguntas y dudas relevantes, quién las planteó, las
respuestas recibidas y si quedaron pendientes.

Se procesa toda la transcripción en bloques de hasta 12.000 caracteres,
respetando párrafos y palabras cuando es posible. Cada bloque dispone de
512 a 950 tokens de salida según su tamaño y el límite de Groq. Si hay varios
bloques, una segunda pasada reconcilia temas repetidos y preguntas que reciben
respuesta en otro bloque. Para entradas muy extensas, la fusión se hace
jerárquicamente en lotes dentro del límite de entrada. Un único bloque no
requiere esa llamada adicional.

Si una respuesta se trunca, se divide la entrada afectada y se procesan sus
partes. Cuando una fusión no cabe en una sola respuesta, se entregan las partes
completas; pueden existir temas repetidos o relaciones sin reconciliar entre
ellas, y la incidencia se registra en los logs. No se entrega la respuesta
truncada. Este mecanismo puede requerir más llamadas y no garantiza que el modelo
conserve cada detalle.

Un texto breve requiere una petición; las transcripciones largas requieren una
por bloque y llamadas adicionales de fusión, ejecutadas secuencialmente, más
posibles reintentos. Esto aumenta coste y tiempo según la longitud. La fusión
solo puede reconciliar información que siga presente en los resúmenes parciales;
no garantiza recuperar omisiones ni resolver ambigüedades. El timeout se ajusta
a la cantidad de bloques y fusiones prevista. Los resúmenes que exceden un
mensaje se dividen para Telegram manteniendo la retención habitual.

Los audios se pueden transcribir en paralelo, pero el bot genera los resúmenes
de uno en uno para evitar solicitudes de resumen simultáneas a Groq. Si hay más
de un resumen pendiente, el mensaje de estado permanece mientras espera su turno.
Si Groq indica un límite temporal, el bot informa de la espera, respeta el mayor
plazo indicado con un margen adicional y reintenta solo el bloque o la fusión
afectados. Al continuar, actualiza el estado y conserva los bloques ya procesados.
Si se repite el límite temporal, vuelve a esperar y reintentar el mismo bloque,
hasta cuatro veces, con un máximo de 120 segundos por espera. Si el reintento se
trunca, se subdivide la entrada; ante otros fallos se informa del error sin
presentar un resumen incompleto.

Las respuestas vacías o JSON incompleto/inválido se reintentan de forma acotada,
excepto si son el fallo posterior a una espera por cuota. Si persiste el error,
se informa en lugar de mostrar un resumen parcial como completo. Si un bloque
truncado no puede subdividirse más, también se informa del fallo. El fallback de
texto plano existente se conserva con aviso en logs.

Estas garantías de procesamiento se prueban con
`python -m unittest test_summarizer test_formatter test_handlers` y mocks.
No sustituyen una evaluación de fidelidad y cobertura con respuestas reales
del modelo, que requiere autorización y material no privado.

---

## ⚙️ Instalación

### Local (Desarrollo)

```bash
# Clonar
git clone <tu-repo>
cd Transcriber-Bot

# Dependencias
pip install -r requirements.txt

# Configurar .env
cp .env.example .env
# Editar .env con tus credenciales

# Ejecutar
python main.py
```

### Render (Producción)

Ver [DEPLOY_RENDER.md](DEPLOY_RENDER.md) para instrucciones paso a paso.

TL;DR:
1. Push a GitHub
2. Crear Web Service en Render
3. Configurar variables de entorno
4. ¡Listo! Auto-deploys en cada push

---

## 🔧 Variables de Entorno

| Variable | Tipo | Requerida |
|---|---|---|
| `TELEGRAM_TOKEN` | str | ✅ Sí |
| `GROQ_API_KEY` | str | ✅ Sí |
| `WEBHOOK_URL` | str | ✅ Sí |
| `WEBHOOK_SECRET` | str | ✅ Sí |
| `WEBHOOK_PATH` | str | ❌ No (default: webhook) |
| `PORT` | int | ❌ No (default: 8000) |
| `TELEGRAM_LOCAL_MODE` | bool | ❌ No (default: false) |
| `TELEGRAM_API_BASE_URL` | str | ❌ No |
| `TELEGRAM_API_FILE_URL` | str | ❌ No |

Ver `.env.example` para template.

---

## 💬 Comandos del Bot

```
/start          Mensaje de bienvenida y guía rápida
/ayuda          Ayuda completa + formatos soportados
/help           Alias de /ayuda
/modo           Elegir transcripción, resumen o ambos
```

Al reenviar uno o varios audios, el bot muestra un selector antes de iniciar el
procesamiento. La opción elegida se aplica a todos los reenvíos pendientes y
queda guardada para los audios enviados normalmente.

## Privacidad y retención

- El bot programa el borrado de los audios recibidos y de sus propios mensajes (incluidas las transcripciones, los resúmenes y los selectores) al cumplir 24 horas. Hace una limpieza al iniciar y luego periódicamente; reintenta los borrados que Telegram rechace.
- Telegram solo permite borrar mensajes de menos de 48 horas. Si el bot permanece detenido hasta superar ese límite, ya no podrá borrarlos; en grupos también necesita permisos para borrar mensajes de otras personas. Por eso las 24 horas son un objetivo, no una garantía de borrado remoto.
- Las preferencias y los reenvíos pendientes se eliminan del estado local tras un día sin actividad. Los archivos temporales de procesamiento se eliminan al terminar el procesamiento.
- Esta función no puede borrar copias guardadas o reenviadas por otras personas ni controlar cuánto tiempo conservan los datos Telegram, Groq o el servicio de alojamiento. Tampoco registra mensajes anteriores a su despliegue.

---

## 📤 Entrada Soportada

- 🎙️ **Notas de voz** (Telegram voice)
- 🎵 **Audios** (MP3, M4A, WAV, OGG, FLAC)
- 🎬 **Video notas** (MP4 con audio)

**Límite de tamaño:** 20 MB (configurable en `config.py`)

---

## 📊 Flujo de Procesamiento

```
Usuario envía audio
        ↓
Validar tamaño (<20 MB)
        ↓
Descargar archivo
        ↓
Validar descarga (existe + no vacío)
        ↓
¿Audio > 6 min?  ┐
                 ├→ Sí: Dividir en chunks con ffmpeg
                 └→ No: Transcribir directamente
        ↓
Obtener transcripción de Whisper
        ↓
Formatear párrafos (pausas + puntuación)
        ↓
Enviar transcripción (streaming párrafo a párrafo)
        ↓
¿El modo incluye resumen?
        ├→ Sí: Generar resumen con el modelo configurado
        └→ No: Fin
```

---

## 🛡️ Validaciones

### Al Startup
- ✅ Variables de entorno obligatorias
- ✅ GROQ_API_KEY válida (test de conexión)
- ✅ ffmpeg disponible (opcional)

### Por Archivo
- ✅ Tamaño dentro de límite
- ✅ Archivo descargado correctamente
- ✅ No está vacío

### Por Transcripción
- ✅ Detección de voz
- ✅ Reintentos automáticos en errores transitorios
- ✅ Timeout controlado

---

## 📈 Mejoras Implementadas

Comparado con versión monolítica:

| Aspecto | Antes | Después |
|--------|-------|---------|
| **Estructura** | 1 archivo 1000+ líneas | 7 módulos especializados |
| **Validación API** | Manual | Automática al startup |
| **Validación Archivo** | Básica | Completa (existe + tamaño) |
| **Mensajes** | Genéricos | Informativos con progreso |
| **Errores** | Genéricos | Específicos por tipo |
| **Logging** | Mínimo | Detallado con emojis |
| **Testing** | No | Imports compilados verificados |
| **Documentación** | Básica | Completa (4 guías) |

Ver [IMPROVEMENTS.md](IMPROVEMENTS.md) para detalles.

---

## ✅ Verificación de Producción

Todo verificado:
- ✅ 7 módulos Python compilados
- ✅ Todos los handlers registrados
- ✅ Todas las dependencias en requirements.txt
- ✅ Procfile apunta a main.py
- ✅ Validaciones de startup funcionales
- ✅ Documentación completa

Ver [PRODUCTION_CHECKLIST.md](PRODUCTION_CHECKLIST.md) para detalles.

---

## 🚀 Deploying

### Render Free (Recomendado)
1. Pushea a GitHub
2. Crea Web Service en Render
3. Configura variables de entorno
4. ¡Listo! Auto-deploys en cada push

Ver [DEPLOY_RENDER.md](DEPLOY_RENDER.md) para instrucciones completas.

### Otro Hosting
- Heroku: Mismo proceso (Procfile)
- VPS: `python main.py` con reverse proxy (nginx)
- Local: Ejecutar `python main.py` con `WEBHOOK_URL` como localhost o túnel

---

## 🧪 Testing

```bash
# Compilar y verificar sintaxis
python -m py_compile *.py

# Importar todos los módulos
python -c "import config, utils, formatter, transcriber, summarizer, handlers, main; print('✅ OK')"

# Validar producción
python -c "import asyncio; from utils import validate_groq_api; ..."
```

---

## 📚 Documentación

| Documento | Contenido |
|---|---|
| **ARCHITECTURE.md** | Estructura modular + dependencias + cómo funciona |
| **IMPROVEMENTS.md** | Listado detallado de mejoras implementadas |
| **PRODUCTION_CHECKLIST.md** | Verificación exhaustiva antes de publicar |
| **DEPLOY_RENDER.md** | Guía paso a paso para Render |
| **RENDER_FREE_WEBHOOK.md** | Información general de webhook |

---

## Agentes de desarrollo en VS Code

El proyecto incluye seis [agentes personalizados](.github/agents) y una
[base de instrucciones compartida](.github/copilot-instructions.md).

| Agente | Responsabilidad |
|---|---|
| [coordinador](.github/agents/coordinador.agent.md) | Delimitar tareas, delegar cuando aporte valor e integrar cambios compartidos. |
| [telegram](.github/agents/telegram.agent.md) | Comandos, modos, callbacks, mensajes, preferencias y retención. |
| [transcripcion](.github/agents/transcripcion.agent.md) | Whisper, ffmpeg, fragmentación, solapamiento y segmentos. |
| [resumen-ia](.github/agents/resumen-ia.agent.md) | Exclusivamente desarrollo de prompts, límites, JSON por temas y pruebas del resumen IA. |
| [infraestructura](.github/agents/infraestructura.agent.md) | Configuración, arranque, webhook, Bot API local y documentación de Render. |
| [qa](.github/agents/qa.agent.md) | Revisar cambios y ejecutar pruebas, sin herramientas de edición. |

Abre este repositorio en VS Code con Copilot y selecciona `coordinador` en el
selector de agentes del chat. También puedes elegir directamente un especialista
para una tarea acotada. Por ejemplo:

> Revisa el manejo de respuestas JSON malformadas en el resumen IA. Coordina
> una corrección con resumen-ia, conserva los modos de Telegram y valida con
> mocks y las pruebas afectadas.

El coordinador evita delegaciones pequeñas y cambios paralelos en el mismo
archivo. Los especialistas no crean subagentes. Todos heredan el modelo
seleccionado en VS Code; ese modelo es independiente de `SUMMARY_MODEL` del bot.
No se autorizan automáticamente despliegues, commits, acceso a secretos ni
llamadas a servicios reales.

Para comprobar la configuración en tu instalación, verifica que aparezcan los
seis nombres en el selector y solicita al coordinador una tarea de lectura
acotada que invoque `resumen-ia`. Si no aparecen, recarga la ventana y revisa
la compatibilidad y habilitación de agentes personalizados en tu versión de
Copilot. La validación de archivos no sustituye esta comprobación del host.
QA no tiene herramientas de edición, pero sí terminal para pruebas: su
prohibición de modificar fuentes es una instrucción, no un aislamiento técnico.

Las pruebas existentes usan `unittest` y mocks, sin necesitar Telegram o Groq
reales:

```powershell
python -m unittest test_formatter test_handlers
python -m unittest discover
git diff --check
```

Las pruebas de formato no evalúan por sí solas la calidad de los prompts ni las
respuestas reales del proveedor. Estos agentes ayudan a desarrollar el proyecto:
**no se ejecutan dentro del bot ni modifican sus funcionalidades en producción**.
Los agentes runtime requieren un diseño y aprobación separados.

---

## 🤝 Contribuciones

Futuras mejoras (opcionales):
- [ ] Tests unitarios
- [ ] Persistencia de transcripciones
- [ ] Estadísticas de uso
- [ ] Soporte para más idiomas
- [ ] Caché de resúmenes
- [ ] Límites por usuario

---

## ⚖️ Licencia

MIT (o la que elijas)

---

## 📧 Soporte

- 📖 Revisa la documentación
- 🐛 Verifica los logs en Render
- 🔧 Consulta ARCHITECTURE.md para el código

---

## 🎉 ¡Listo para Producción!

Todo está verificado y listo. Puedes publicar con confianza.

**Próximos pasos:**
1. Leer [DEPLOY_RENDER.md](DEPLOY_RENDER.md)
2. Configurar en Render
3. ¡Disfrutar tu bot! 🚀
