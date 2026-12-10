# 🎙️ Bot de Transcripción - Guía de Arquitectura

## Estructura Modular

La aplicación está organizada en módulos Python siguiendo patrones estándar:

### 📁 Módulos

| Módulo | Responsabilidad |
|--------|-----------------|
| **`config.py`** | Variables de entorno y constantes centralizadas |
| **`utils.py`** | Validación (API/archivos), helpers de Telegram, formateo |
| **`formatter.py`** | Formateo de transcripciones, párrafos, resúmenes |
| **`transcriber.py`** | Lógica de transcripción con Groq Whisper + manejo de audios largos |
| **`summarizer.py`** | Resumen por temas de la fuente completa con Groq y modelo configurable |
| **`handlers.py`** | Handlers de comandos y procesamiento de audios |
| **`main.py`** | Punto de entrada: validación al startup + configuración webhook |

### 🔄 Dependencias entre módulos

```
main.py
  ├── config.py (constantes globales)
  ├── utils.py (validación de startup)
  │   └── config.py
  └── handlers.py (lógica de eventos)
      ├── config.py
      ├── utils.py (safe_edit, validate_downloaded_file)
      ├── transcriber.py (transcribe, transcribe_long_audio)
      │   ├── config.py
      │   ├── formatter.py (parse_transcription_result, etc)
      │   │   ├── config.py
      │   │   └── formatter.py helpers
      │   └── utils.py (safe_edit)
      ├── summarizer.py (summarize)
      │   ├── config.py
      │   └── formatter.py (split_text, JSON y temas)
      └── formatter.py (stream_text)
```

---

## Resumen de transcripciones completas

- `MAX_SUMMARY_INPUT = 12000` limita cada bloque de entrada, no la transcripción
  completa. La división conserva el contenido y evita fronteras naturales muy
  tempranas cuando existe otra cerca del límite.
- `summarize` procesa bloques secuencialmente y, cuando hay varios, fusiona sus
  resúmenes en pasadas jerárquicas limitadas por `MAX_SUMMARY_INPUT`. La fusión
  intenta combinar temas repetidos y preguntas respondidas en otros bloques;
  trabaja solo con los datos que sobrevivieron a la primera pasada. Un único
  bloque no necesita una llamada adicional.
- Si una respuesta se trunca, se subdivide el bloque de entrada hasta seis
  niveles. Una fusión truncada se divide por fragmentos de resúmenes validados;
  si no cabe una fusión global, se entregan las partes y se registra un aviso.
  Puede haber duplicados o relaciones entre partes que no se reconcilian. La
  fragmentación no garantiza la fidelidad del modelo ni utiliza JSON truncado.
- `posicion_inicial` ordena temas dentro de cada bloque o lote. La pasada de
  fusión recibe los resúmenes en orden y reconstruye el orden global
  aproximadamente; no es una posición exacta dentro de la transcripción.
- El presupuesto por petición es
  `min(950, max(512, ceil(caracteres / 3) + 512))` tokens de salida. El máximo
  deja margen bajo el límite OTPM de 1.000 tokens observado en Groq. Es una
  heurística, no un conteo real de tokens ni una evaluación de calidad; el prompt
  mantiene sus instrucciones de detalle y fidelidad.
- No se recortan los puntos a 32 palabras. `handlers.py` divide la entrega por
  el límite Telegram y conserva el seguimiento de mensajes para retención.
- Cada bloque y llamada de fusión tiene `SUMMARY_MAX_RETRIES` intentos para
  errores transitorios, timeout por llamada y backoff. Ante un 429 temporal,
  se conserva el progreso y se reintenta la llamada afectada hasta cuatro veces,
  tras el mayor plazo indicado por `Retry-After` o el mensaje de Groq, más dos
  segundos. Si no indica plazo, se espera un minuto más el margen. Una espera
  superior a 120 segundos se comunica como error.
  Si el reintento se trunca, se subdivide la entrada; si la petición es demasiado
  grande o el reintento falla por otra causa, se informa del error.
  El mensaje de estado de Telegram refleja la espera y la reanudación; el timeout
  global se amplía por el tiempo de espera comunicado y las llamadas adicionales
  de subdivisión.
  Se desactivan los reintentos internos del SDK de resumen para evitar duplicar
  esta política. El timeout global contempla una llamada por bloque y hasta
  `n - 1` llamadas de fusión para `n` bloques en el caso habitual; si los
  resúmenes parciales son excepcionalmente extensos, la jerarquía puede requerir
  más pasadas.
- Las transcripciones pueden procesarse en paralelo, pero el handler serializa
  las generaciones completas de resumen para no enviar simultáneamente
  solicitudes de resumen independientes a Groq. El timeout propio empieza al
  obtener el turno; el tiempo en cola no se confunde con un timeout del proveedor.
- Los logs de resumen correlacionan cada ejecución y registran modelo, tamaños,
  bloque/fusión, intento, duración, tipo y estado HTTP del error, además del ID
  de petición del proveedor si está disponible. No registran transcripciones ni
  respuestas generadas.
- Las respuestas JSON inválidas se reintentan, salvo si el error se produce tras
  una espera por cuota. Si un bloque no puede completarse, no se devuelve un
  resumen parcial. Texto plano no JSON conserva el fallback existente con
  logging visible.
- Tests: `python -m unittest test_summarizer test_formatter test_handlers`,
  exclusivamente con fixtures y mocks; no prueban fidelidad de un modelo real.

---

## ✨ Mejoras Implementadas

### 1. **Modularización**
- Separación de responsabilidades en 7 módulos especializados
- Facilita testing y reutilización de código
- Mejora legibilidad y mantenibilidad

### 2. **Validación Robusta**
- ✅ Validación de `GROQ_API_KEY` al iniciar (test de conexión)
- ✅ Validación de archivo descargado (existe + tamaño > 0)
- ✅ Validación de variables de entorno obligatorias
- ✅ Mensajes de error específicos y útiles

### 3. **Mensajes de Carga Mejorados**
- 🎙️ Tipo de archivo y duración en primer mensaje
- 📥 Progreso de descarga con tamaño del archivo
- 🔧 Estado detallado para audios largos (`X/Y trozos`)
- ⏳ Indicadores visuales con emojis (✅, ❌, ⏳, 🔧)

### 4. **Mejor Manejo de Errores**
- Errores diferenciados con mensajes específicos:
  - Saturación de servicio (rate limiting)
  - Timeout en transcripción
  - API key inválida
  - ffmpeg no disponible
  - Archivo descargado inválido
- Logging detallado para debugging

### 5. **Logging de Startup**
- Validación de Groq API con resultado visible
- Detección automática de ffmpeg
- Información de webhook al iniciar
- Timeline clara de validaciones

---

## 🚀 Ejecución

### Desarrollo Local
```bash
# Instalar dependencias
pip install -r requirements.txt

# Configurar variables de entorno
export TELEGRAM_TOKEN="..."
export GROQ_API_KEY="..."
export WEBHOOK_URL="https://tu-dominio.com"
export WEBHOOK_SECRET="tu-secreto-aleatorio"

# Ejecutar
python main.py
```

### Deploy en Render
- El `Procfile` ya apunta a `python main.py`
- Todas las validaciones se ejecutan al startup
- Si alguna validación falla, el servicio se detiene con código de error

---

## 🔧 Configuración Avanzada

### Modo Bot API Local
Para usar servidor Bot API local en lugar de la nube:

```bash
export TELEGRAM_LOCAL_MODE=true
export TELEGRAM_API_BASE_URL="http://localhost:8081"
export TELEGRAM_API_FILE_URL="http://localhost:8081"
```

### Webhook Flexible
- `WEBHOOK_URL` con path: `https://tu-servicio.com/webhook`
- `WEBHOOK_URL` sin path: se añade automáticamente `WEBHOOK_PATH`

---

## 📊 Constantes Configurables

En `config.py`:

```python
SUMMARY_MIN_SECONDS = 40          # Duración mínima para resumen
MAX_FILE_SIZE_MB = 20             # Límite de tamaño
LONG_AUDIO_THRESHOLD_SECONDS = 1200  # 20 min
AUDIO_CHUNK_SECONDS = 300         # Trozos de 5 min
TRANSCRIBE_MAX_RETRIES = 3        # Reintentos en error
PROCESSING_CONCURRENCY = 2        # Audios simultáneos
```

---

## 🧪 Testing de Módulos

```bash
# Test de sintaxis
python -m py_compile *.py

# Test de imports
python -c "import config, utils, formatter, transcriber, summarizer, handlers; print('✅ OK')"

# Test de validación de Groq API
python -c "
import asyncio
from utils import validate_groq_api
import os
api_key = os.environ.get('GROQ_API_KEY')
is_valid, msg = asyncio.run(validate_groq_api(api_key))
print(msg)
"
```

---

## 📝 Notas de Implementación

- Todos los módulos son compatibles con Python 3.8+
- Type hints incluidos donde es relevante
- Logging con formato coherente
- Manejo de excepciones específico en cada capa
- Compatible con Bot API local y nube
- Soporta audios de cualquier duración (con ffmpeg)
