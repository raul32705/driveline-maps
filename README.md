# driveline-maps

The map of Romania used by the DriveLine navigation app, built from OpenStreetMap.

- **Releases**: `romania` holds `manifest.json`, which names the newest build; `romania-YYYYMMDD`
  holds that build: one file (`b<by>_<bx>.dlb`) per block of 32 × 32 map tiles (about 28 × 20 km).
  The app downloads a block when you drive into it and keeps it for offline use.
- **Built by** [`tools/build_pack.py`](tools/build_pack.py) in the
  [Build the map of Romania](.github/workflows/romania.yml) workflow, every month and on demand
  (Actions → Build the map of Romania → Run workflow).
- **Contents**: roads with their lanes, turn lanes, speed limits, bridges and tunnels; buildings with
  heights and roof shapes; land cover (forests, fields, parks, water); rivers, railways and guard rails;
  traffic lights, stop and give-way signs, crossings and street lamps; important places (fuel and charging stations, hospitals, police, fire stations, pharmacies, supermarkets, train and bus stations).

## License

The map data is © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright) and is
available under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
See [LICENSE](LICENSE). The builder code in `tools/` may be used freely.
