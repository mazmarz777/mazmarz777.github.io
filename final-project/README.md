# Ink Marker Production Line

A classroom production-line simulator with a Python backend, browser HMI, quality control, a maintenance work-order module, a SCADA-style live overview, InfluxDB time-series storage, and a provisioned Grafana dashboard.

## Run with Docker Desktop

1. Start Docker Desktop and wait for its engine to finish starting.
2. In PowerShell, from this project folder, copy the example settings:

   ```powershell
   Copy-Item .env.example .env
   ```

   The example values are for local demonstration only. Replace the passwords and InfluxDB token before exposing the services to a network.
3. Build and start the services:

   ```powershell
   docker compose up --build
   ```
4. Open:
   - HMI: <http://localhost:18080>
   - Grafana dashboard: <http://localhost:13000/d/marker-line/ink-marker-line>
   - InfluxDB: <http://localhost:18086>

   Grafana's initial username and password are the `GRAFANA_ADMIN_USER` and `GRAFANA_ADMIN_PASSWORD` values in `.env`.

The first start downloads the service images and can take several minutes. Stop the services with `Ctrl+C`, then run `docker compose down`. The named volumes retain InfluxDB and Grafana data; `docker compose down -v` deletes that data.

Open the HMI at **<http://localhost:18080>** after the services start. Do not open `index.html` directly or use VS Code Live Server: those serve only the page, so `/api/status` returns HTML instead of backend JSON and the HMI reports “Backend unavailable.” If that happens, stop Live Server, run `docker compose up --build` in the project folder, and reload `http://localhost:18080`.

## Production-line behavior

- **Start** begins the Python simulation. Each marker uses cap, tip, plug, body, and wadding (the ink reservoir), with component QC and parts bins before assembly.
- **Stop** finishes the current marker, then stops the line.
- **Reset** clears the current counters and component-bin quantities. Reset is blocked during an active maintenance work order. Historical InfluxDB points remain available in Grafana.
- **Ship bin** moves stored markers to the shipped count when the line is stopped. When storage reaches 100 markers during production, all 100 ship automatically and the line continues.
- Every 13th marker is rejected at final QC with the reason **Ink flow below specification**. The HMI shows the defective marker and reason.
- An InfluxDB connection/write failure faults the machine. The HMI displays the fault and requires a reset after the issue is resolved.

The Python backend writes machine state, temperature, parts produced, QC result, good and defective marker counts, storage/shipping totals, and component-bin levels to the `production` InfluxDB bucket. Grafana is provisioned with panels for temperature, parts produced, machine state, and defective markers.

- **Quality control** shows the inspection count, pass rate, latest marker result, and rejection history.
- **Maintenance / CMMS** stores preventive and corrective work orders in SQLite. Starting an order places the line in maintenance mode; production, reset, and shipment controls are blocked until the active order is completed. Work orders persist in the `cmms-data` Docker volume, including across container restarts.
- **SCADA** displays live simulated tags and alarms for machine state, temperature, production, QC, component-bin stock, and InfluxDB connectivity. This is a software simulation and is not connected to a PLC or physical equipment.

The HMI and Grafana are exposed on local ports `18080` and `13000`; InfluxDB uses `18086`. The CMMS database is kept separately from InfluxDB telemetry.

## Run the Python tests

The backend and tests use only the Python standard library:

```powershell
python -m unittest discover -s tests -v
```

For local development without Docker, run InfluxDB separately, set `INFLUXDB_URL`, `INFLUXDB_ORG`, `INFLUXDB_BUCKET`, and `INFLUXDB_TOKEN` in the shell, then start the app with:

```powershell
python -m backend.app
```
