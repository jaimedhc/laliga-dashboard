# Dashboard de LaLiga y la Premier League 2026-27

Páginas que se actualizan solas con los datos de football-data.co.uk: clasificación, ficha de cada equipo,
análisis de cada partido (con el cruce contra rivales parecidos), predicciones comparadas con el mercado,
tendencias claras, simulación del resto de la liga, historial de predicciones y lo que el modelo aprende
cada jornada. Solo usa datos de esta temporada.

- LaLiga: https://jaimedhc.github.io/laliga-dashboard/
- Premier League: https://jaimedhc.github.io/laliga-dashboard/premier.html
- Champions League (fase liga): https://jaimedhc.github.io/laliga-dashboard/champions.html

## Archivos

| Archivo | Qué es |
|---|---|
| `leagues.py` | Configuración de cada liga: fuentes, nombres, plazas europeas, desempates. Para añadir otra liga se copia un bloque. |
| `build.py` | Descarga los datos, ejecuta los modelos y genera la página y el registro de cada liga. |
| `model.py` | Los modelos estadísticos (goles, estadísticas, simulación, pruebas, aprendizaje, árbitros, tendencias y registro). |
| `template.html`, `style.css`, `app.js` | La página: estructura, estilos y lógica. `build.py` los une en cada página. |
| `calendario.json` | Calendario de LaLiga de la RFEF (base y respaldo). |
| `fechas.json`, `fechas_premier.json` | Fechas corregidas a mano de partidos movidos (opcional). |
| `apuestas.json` | Tus apuestas (partido, cuota, importe y patas). Se comprueban solas con los datos de cada partido en la pestaña **Mis apuestas**. |
| `players.py` | Jugadores de LaLiga desde API-Football (solo funciona con un plan de pago; si no, no hace nada). |
| `.github/workflows/update.yml` | La tarea automática. |
| `index.html`, `premier.html`, `champions.html` | Las páginas generadas. **No las edites**: se reescriben en cada actualización. |
| `predictions.json`, `predictions_premier.json`, `predictions_champions.json` | Registros de predicciones y del aprendizaje. **No los borres**: son el historial congelado. |
| `partidos_champions.json` | Partidos de la Champions descargados de ESPN (estadísticas y cuotas). Los terminados no se vuelven a pedir. |
| `calendario_of_laliga.json`, `calendario_premier.json` | Última copia buena del calendario abierto de openfootball (se reescriben solos). |
| `estado.json` | Resultado de la última actualización de cada liga. |
| `novedades_laliga.json`, `novedades_premier.json` | Últimas bajas, dudas y titulares guardados (se usan si una fuente falla). |
| `jugadores_laliga.json` | Actas de cada jornada de LaLiga en Biwenger (titulares, minutos, goles y asistencias de cada jugador). Las jornadas terminadas no se vuelven a pedir. |

## Cómo se actualiza

- Cada dos horas (GitHub retrasa o se salta a veces las ejecuciones programadas, así que se programan de sobra) y cada vez
  que subes alguno de los archivos de la tabla.
- Las fechas y horas de las próximas jornadas se ponen solas en cuanto la liga las anuncia (TheSportsDB) y, unos días antes, se confirman con football-data.
- Las bajas salen de Biwenger (LaLiga) y del Fantasy Premier League, y los titulares, de Google News (no se vuelven a pedir
  si tienen menos de 90 minutos).
  Cada baja se cruza con lo que ha jugado ese jugador esta temporada (titularidades, minutos, goles y asistencias) y el análisis
  de partido resume lo importante: si falta el máximo goleador, el portero titular o varios titulares habituales (titular en al menos
  la mitad de los partidos), si la baja es nueva, y qué parte del partido puede estar estimando mal el modelo por ello.
- A mano: pestaña **Actions > Actualizar dashboard > Run workflow**.
- Si una liga falla, las demás se actualizan igual y la que falla conserva su página anterior; la ejecución
  sale en rojo en Actions para que se vea.
- football-data publica los resultados uno o dos días después de cada jornada, y las cuotas (y en Inglaterra
  los árbitros) de los próximos partidos unos días antes.

## Qué aprende el modelo

En cada actualización repite la prueba retrospectiva (cada partido predicho solo con los anteriores) y:

1. Elige entre varias versiones del modelo de goles la que mejor ha predicho; solo cambia si la mejora supera el error.
2. Aprende cuánto pesar frente a las cuotas del mercado (la mezcla de modelo y mercado con mejor log-loss).
3. Si el CSV trae el árbitro (Premier), estima su efecto en tarjetas y faltas y lo aplica si no empeora la prueba.
4. Corrige la probabilidad de las tendencias con lo que se han cumplido las anteriores.
5. Para cada estadística, aprende cuánto fiarse de sí mismo frente a la media de la liga (de 0 a 100 %, el peso que menos
   se equivoca por equipo en la prueba retrospectiva). Todas las cifras de estadísticas de la página usan esa mezcla. Las rojas
   no se modelan: son tan pocas que ningún modelo mejora a la media.

Todo se ve en la pestaña **Aprendizaje** y queda guardado en el registro de cada liga.

## Champions League

football-data no cubre la Champions, así que su página sale de ESPN: resultados, marcador al descanso, tiros, tiros a puerta,
córners, faltas, amarillas, fechas y horas, y cuotas de DraftKings (1X2, goles y hándicap). No hay xG, así que el modelo de
goles usa solo los goles. Con 8 partidos por equipo como mucho, el modelo conoce poco a cada equipo; por eso, en las
estadísticas, aprende a mezclar su predicción con la de las cuotas (la ventaja que las casas dan a cada equipo predice sus
tiros o sus córners) y con la media de la competición. La clasificación sigue el art. 18 del reglamento de la UEFA y la
simulación da la probabilidad de acabar entre los 8 primeros (octavos), entre los 24 (ronda previa) o eliminado. Las bajas
son las de LaLiga y la Premier para sus equipos (sin las sanciones de liga, que no cuentan en Europa). Las eliminatorias,
desde febrero, aún no se modelan. Para apostar en la Champions, en `apuestas.json` se pone `"liga": "champions"` y el
partido con los nombres de ESPN (por ejemplo `"Real Madrid|PSV Eindhoven"`).

## Mis apuestas

Cada apuesta de `apuestas.json` lleva la liga, el partido (`"Local|Visitante"` con los nombres del CSV), el texto, la cuota,
el importe y sus patas (una combinada tiene varias). Tipos de pata:

- `{"tipo": "mas", "estadistica": "tiros", "equipo": "local", "linea": 15.5}` (también `"menos"`, y `"equipo": "visitante"` o `"total"`)
- `{"tipo": "ganador", "estadistica": "corners", "equipo": "local"}`: quién tiene más; un empate en la estadística pierde
- `{"tipo": "resultado", "equipo": "local"}` (o `"empate"`, `"visitante"`)
- `{"tipo": "handicap", "equipo": "visitante", "linea": 3.5}`: hándicap asiático de goles (líneas enteras o de ,5); con `"estadistica": "corners"` (u otra), de esa estadística

Estadísticas: goles, tiros, tiros a puerta, corners, faltas, amarillas (las rojas no se modelan). La página marca cada apuesta como ganada o perdida
en cuanto football-data publica el partido, y muestra lo que le daba el modelo antes de jugarse.

## Corregir una fecha

Si un partido se aplaza o cambia de día y football-data todavía no lo refleja, añade una línea a
`fechas.json` (LaLiga) o `fechas_premier.json` (Premier) con el formato `"Local|Visitante": "AAAA-MM-DD"`, o
`"AAAA-MM-DD HH:MM"` si se sabe la hora (española), usando los nombres de equipo del CSV (por ejemplo
`"Levante|Ath Bilbao": "2026-10-21"` o `"Barcelona|Ath Madrid": "2026-12-02 21:30"`).

## Probar en local

```
CSV_LALIGA=SP1.csv CSV_PREMIER=E0.csv FIXTURES_PATH=fixtures.csv TODAY=2026-10-25 OUT_DIR=prueba python build.py
```

`LEAGUES=premier` genera solo una liga.
