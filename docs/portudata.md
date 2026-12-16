# PortuData

## Vista global

La vista global se consulta desde Muelle, que usa PostgreSQL. Reúne la carga seca de Patio, que usa SQL Server, y la carga refrigerada del depósito Frío, que usa MySQL. En el informe, vista_contenedores_global se reconstruye con UNION ALL: 4 contenedores secos más 3 refrigerados, 7 filas y 7 identificadores distintos.

Si Patio deja de responder, la vista global se bloquea porque falta el fragmento de carga seca. Las consultas locales del muelle y del depósito frío siguen disponibles. Al reiniciar el patio, el laboratorio del informe recuperó las 7 filas. La autonomía local se conserva, pero la vista global puede fallar. No se promete alta disponibilidad total.

## Estiba

En el plan manual posterior, la estiba figura como tabla propia, junto con reservas, manifiesto y vista_federada, sobre las bases puerto y frío. Ese esquema no es el del informe. El informe usa PatioCentralDB, Contenedores_Seca, movimientos_grua, manifiesto_grua e inventario_camara. No se mezclan las consultas de los dos esquemas: antes de ejecutar hay que identificar el esquema que está activo.
