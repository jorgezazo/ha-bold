# Bold Puerta v3

Esta variante de ha-bold 1.3.0 prepara una conexión Bluetooth con un cilindro
cuando se pulsa el botón de una cancela. Para activar el pomo hace falta
una orden de apertura. Los demás cilindros mantienen el comportamiento original.

## Actualizaciones

La versión 1.3.2 de este fork incluye Bold Puerta v3 y recupera el sensor
«Potencia Bluetooth del pomo». Muestra el ajuste de alcance que comunica
el cilindro en su escala original, sin convertirlo a dBm. Para recibir las
versiones de esta variante, añade `https://github.com/jorgezazo/ha-bold`
al Marketplace y comprueba el propietario en **Ver código fuente**. Los
números de versión del fork y del proyecto original son independientes.
Cada nueva versión del fork debe incluir el archivo `bold.zip` con
`manifest.json` en la raíz y sin datos privados.

## Configuración local

1. Guarda una copia de tu configuración y de la carpeta de la integración.
2. Usa la carpeta `custom_components/bold` de este fork. El dominio sigue siendo
   `bold`, así que solo se puede cargar una versión a la vez. Una actualización
   desde el repositorio original puede sustituir estos cambios.
3. En el directorio de configuración de Home Assistant, junto a
   `configuration.yaml`, crea `bold_entry.json`. Sustituye ambos valores de
   ejemplo por el identificador numérico de Bold del cilindro y la entidad
   del botón de la cancela. Mantén ese archivo fuera del repositorio.

```json
{
  "cylinder": 12345,
  "gate": "button.gate"
}
```

4. Reinicia Home Assistant. Con Bluetooth y Bold Connect disponibles, selecciona
   **Prefer Bluetooth** o **Bluetooth only**. La preconexión requiere uno de
   esos dos métodos. El selector de método y los controles adicionales se
   muestran cuando el cilindro tiene acceso remoto, un Connect asociado y
   Bluetooth disponible en Home Assistant.

Si falta el archivo, la integración usa el comportamiento original. Para
desactivar la personalización completa, retira el archivo y recarga la
integración. Un archivo mal formado provoca un error de configuración.

## Funcionamiento

- Una pulsación reciente inicia una ventana de 10 segundos por defecto.
  Se puede ajustar a 0, 4, 8, 10, 15 o 30 segundos. Con 0 se desactiva la
  preconexión. Hay una pausa de 30 segundos entre preparaciones.
- Si se corta el enlace mientras se espera, puede recuperarse una vez dentro
  de la misma ventana. Al terminar el plazo se libera el enlace.
- Una petición explícita de apertura puede reutilizar la conexión. El ajuste
  de reintentos permite entre 0 y 2 reintentos locales antes de enviar.
  Si el envío pudo producirse y falta la confirmación, se evita repetir la
  orden o enviarla por otra vía. Comprueba el pomo antes de volver a intentarlo.
- El estado de activación del pomo y la posición del cerrojo son datos distintos.

## Diagnóstico sin apertura

Un administrador puede lanzar `bold_diagnostico_preconexion` con el dato
`entity_id` de la cerradura. La prueba respeta los límites de la preconexión
y no envía la orden de activar el pomo. Los atributos `preconexion_resultado`,
`preconexion_ms`, `preconexion_intentos` y `preconexion_perdida_ms` describen
la preparación. Para la última solicitud de apertura consulta
`estado_apertura`, `via_apertura` e `intento_conexion`.

Las pruebas simulan la cerradura. En Python 3.14 con las dependencias de
`requirements_test.txt`, ejecuta `python -m pytest`. Si el simulador falla
al importar `habluetooth.util.recover_adapter`, usa las versiones de
Bluetooth del manifiesto de tu instalación de prueba de Home Assistant.
Para Home Assistant 2026.10.4 corresponden a `habluetooth==7.1.2`,
`bluetooth-auto-recovery==1.6.4` y `bleak==3.0.2`.
