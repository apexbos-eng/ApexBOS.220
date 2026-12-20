# ApexBOS Creator: Railroad Layout Editor, GPS Georeferencing & Verification Studio

> [!IMPORTANT]
> **Disclaimer & Intended Use**: **ApexBOS is NOT a real Positive Train Control (PTC) system and is not affiliated with any railroad or government agency.** ApexBOS is an experimental reference tool designed for amateur train enthusiasts and radio telemetry hobbyists. It attempts to decode 220 MHz digital telemetry packets to facilitate hobbyist research and visualize the status of elements defined on a layout. It must never be used for train movement control, safety-critical railway operations, or commercial dispatching.

**ApexBOS Creator** ([ApexBOSCreator.py](ApexBOSCreator.py)) is the graphical layout design, georeferenced authoring environment, and simulation verification studio of the **ApexBOS** Railroad Dispatcher & Trackside Simulation ecosystem.

Built on Pygame with anti-aliased vector rendering, the Creator allows hobbyists, track enthusiasts, and armchair dispatchers to build precision track network layouts from scratch. It features an innovative **GPS-driven authoring pipeline** that lets operators locate physical rail infrastructure on live satellite and street maps and instantiate georeferenced dispatcher elements directly onto the schematic grid. It also includes an embedded simulation engine, live topology assistant, multi-element relationship inspector, packet playback studio, and automated layout verification auditor.

```
+----------------------------------------------------------------------------------------------------+
|                                    GEOGRAPHIC INGESTION LAYER                                      |
|  OpenStreetMap & ESRI Satellite Tile Cache    <--->    Wayside Telemetry / WIU Cache               |
+--------------------------------------------------+-------------------------------------------------+
                                                   |
                                                   v
+----------------------------------------------------------------------------------------------------+
|                     APEXBOS CREATOR STUDIO (ApexBOSCreator.py Layout Studio)                       |
|                                                                                                    |
|  [ GPS-Driven Design ]      --> [ Schematic Vector Grid ]   --> [ Topological Assistant ]          |
|  - Fullscreen Big Map (B)       - 24px Logical Grid Scale       - Auto-Connection Wiring ('a')     |
|  - Real-World Satellite Pick    - 1-Cell Gapless Welding        - Interlocking Path Solvers        |
|  - Grid Position Estimation     - 45-Degree Route Geometry      - Split & Join Tracks ('p')        |
|                                                                                                    |
|  [ Relationship Inspector ]                                 [ Simulation & Verification ]          |
|  - Shift+Hover: Legs, Guards & Blocks                       - All Stop ('S') & Crank Engine ('k')  |
|  - Signal Guard & Rear Track Highlighting                   - Green Path Alignment Check           |
|  - In-Place Property Editor & Wi-Fi WIU Mapper              - Automated Topological Audit ('v')    |
|  - Reusable Sub-Layout Fragments (Ctrl+F)                   - Recorded Packet Playback (Space)     |
+--------------------------------------------------+-------------------------------------------------+
                                                   |
                                                   v
+----------------------------------------------------------------------------------------------------+
|                                      SIMULATION DISTRIBUTION                                       |
|  - Local Layout JSON (`layouts/*.json`)                                                            |
|  - Banc Cloud Remote Repository (Ctrl+Shift+B)                                                     |
|  - Dispatcher Engine Runtime (dispatcher_engine.py / ApexBOS.220.py)                               |
+----------------------------------------------------------------------------------------------------+
```

---

## Table of Contents

1. [Architectural Overview & Design Philosophy](#architectural-overview--design-philosophy)
2. [Interface Overview & Visual Gallery](#interface-overview--visual-gallery)
   - [Main Editor Canvas (`CreatorMainScreen.png`)](#main-editor-canvas-creatormainscreenpng)
   - [Big Map Georeferencing Modal (`CreatorBigMapGPS.png`)](#big-map-georeferencing-modal-creatorbigmapgpspng)
   - [Element Type Selector (`CreatorElementTypeSelector.png`)](#element-type-selector-creatorelementtypeselectorpng)
   - [In-Place Property Editor (`CreatorInplaceEditor.png`)](#in-place-property-editor-creatorinplaceeditorpng)
   - [Related Element Hover Highlighting (`CreatorRelatedElementsHover.png`)](#related-element-hover-highlighting-creatorrelatedelementshoverpng)
   - [Simulation & Verification Studio (`CreatorSimulationVerification.png`)](#simulation--verification-studio-creatorsimulationverificationpng)
   - [WIU / CTC Discovery Auto-Import Prompt (`CreatorWiuDiscoveryPrompt.png`)](#wiu--ctc-discovery-auto-import-prompt-creatorwiudiscoverypromptpng)
3. [GPS-Driven Layout Authoring Tutorial](#gps-driven-layout-authoring-tutorial)
   - [Concept: Grounding Schematics in Real Geography](#concept-grounding-schematics-in-real-geography)
   - [Step-by-Step Walkthrough: Building a Simple Interlocking](#step-by-step-walkthrough-building-a-simple-interlocking)
   - [Adjusting Map View Radius & Estimated Grid Scale](#adjusting-map-view-radius--estimated-grid-scale)
4. [Schematic Editing & Track Geometry Engine](#schematic-editing--track-geometry-engine)
   - [Placement Tools (Tracks, Turnouts, Signals, Crossings, Base Stations)](#placement-tools-tracks-turnouts-signals-crossings-base-stations)
   - [1-Cell Gapless Track Welding & 45-Degree Geometry](#1-cell-gapless-track-welding--45-degree-geometry)
   - [Track Splitting (`'p'`) & Handle-Based Reshaping](#track-splitting-p--handle-based-reshaping)
   - [Multi-Selection, Box Selection & Bulk Movement](#multi-selection-box-selection--bulk-movement)
5. [Topology Assistant & Connection Wiring](#topology-assistant--connection-wiring)
   - [Automatic Adjacency Suggestion (`'a'`)](#automatic-adjacency-suggestion-a)
   - [Track Neighbor Relationships (`N`, `S`, `E`, `W`)](#track-neighbor-relationships-n-s-e-w)
   - [Turnout Common, Normal & Reverse Route Binding](#turnout-common-normal--reverse-route-binding)
   - [Signal Governance, Protected & Rear Block Correlation](#signal-governance-protected--rear-block-correlation)
6. [Related Elements Hover & Attribute Visualization](#related-elements-hover--attribute-visualization)
   - [Track Element Hover: Neighbors & Parallel Tracks](#track-element-hover-neighbors--parallel-tracks)
   - [Signal Element Hover: Protected vs. Rear Blocks](#signal-element-hover-protected-vs-rear-blocks)
   - [Turnout Element Hover: Common, Normal, Reverse & Guard Signals](#turnout-element-hover-common-normal-reverse--guard-signals)
   - [Graphical Element Attribute Indicators (Attrs Toggle)](#graphical-element-attribute-indicators-attrs-toggle)
7. [In-Place Property Editor & WIU Assignment](#in-place-property-editor--wiu-assignment)
   - [Editing Element Properties](#editing-element-properties)
   - [Wayside Interface Unit (WIU ID) Assignment](#wayside-interface-unit-wiu-id-assignment)
   - [Bit Offsets: Signal Aspects, Switch Alignment & Track Occupancy](#bit-offsets-signal-aspects-switch-alignment--track-occupancy)
8. [Simulation, Verification & Packet Playback](#simulation-verification--packet-playback)
   - [Sim Mode & All Signals to Stop (`All Stop(S)` / `'S'`)](#sim-mode--turn-all-signals-to-stop-all-stops--s)
   - [The Crank Engine Simulation (`'k'`)](#the-crank-engine-simulation-k)
   - [Verifying Cleared Green Paths & Route Interlocking](#verifying-cleared-green-paths--route-interlocking)
   - [Automated Layout Topology Audit (`'v'`)](#automated-layout-topology-audit-v)
   - [Recorded Packet Stream Playback (`Space`, `[`, `]`)](#recorded-packet-stream-playback-space---)
9. [Sub-Layout Fragments, Cloud Sync, Merging & Importing](#sub-layout-fragments-cloud-sync-merging--importing)
   - [Saving & Loading Layout Fragments (`Ctrl+F` / `Ctrl+Shift+F`)](#saving--loading-layout-fragments-ctrlf--ctrlshiftf)
   - [ApexBOSBanc Cloud Layout Publishing (`Ctrl+Shift+B`)](#apexbosbanc-cloud-layout-publishing-ctrlshiftb)
   - [Merging External Layout Files (`'m'`)](#merging-external-layout-files-m)
   - [Importing Legacy ATCSMonitor Layouts (`Import from ATCS`)](#importing-legacy-atcsmonitor-layouts-import-from-atcs)
10. [Command-Line Options & Configuration](#command-line-options--configuration)
11. [Interactive Keyboard & Mouse Reference](#interactive-keyboard--mouse-reference)

---

## Architectural Overview & Design Philosophy

Railway dispatcher displays represent a deliberate abstraction: tracks are straightened into clean horizontal lines, curves are normalized to 45-degree angles, and complex interlocking geography is formatted for instant dispatcher legibility. However, modern Positive Train Control systems operate strictly on physical GPS coordinates and microsecond RF telemetry.

ApexBOS Creator bridges this divide through a dual-representation architecture:

```mermaid
flowchart TD
    subgraph Geo["Physical World (GIS Layer)"]
        SAT["Satellite / Street Tile Maps<br/>(OpenStreetMap / ESRI)"]
        GPS_PTS["Physical Rail Assets<br/>(Latitude / Longitude)"]
        SAT --> GPS_PTS
    end

    subgraph Studio["ApexBOS Creator Layout Studio (ApexBOSCreator.py)"]
        BIG_MAP["Big Map Georeferencing Modal<br/>(Hotkey: 'B')"]
        GPS_PTS --> BIG_MAP

        EST_GRID["Grid Coordinate Estimator<br/>(lat/lon to 24px Logical Grid)"]
        BIG_MAP --> EST_GRID

        ELEM_SEL["Element Type Selector<br/>(Track, Turnout, Signal, Xing)"]
        EST_GRID --> ELEM_SEL

        SCHEMATIC["Schematic Layout Grid<br/>(24px Cells, 45-degree Alignment)"]
        ELEM_SEL --> SCHEMATIC

        subgraph CoreTools["Design & Verification Tools"]
            AUTO_ASSIST["Topology Assistant ('a')"]
            HOVER_VIZ["Related Element Hover Highlighting"]
            INPLACE["In-Place Property Editor"]
            CRANK["Crank Engine Simulation ('k')"]
            AUDIT["Verification Auditor ('v')"]
        end

        SCHEMATIC <--> AUTO_ASSIST
        SCHEMATIC <--> HOVER_VIZ
        SCHEMATIC <--> INPLACE
        SCHEMATIC <--> CRANK
        SCHEMATIC <--> AUDIT
    end

    subgraph Output["Simulation Runtime Artifacts"]
        JSON_OUT["Layout JSON Schema<br/>(layouts/*.json)"]
        BANC_OUT["ApexBOSBanc Cloud Registry"]
        SCHEMATIC --> JSON_OUT
        SCHEMATIC --> BANC_OUT
    end
```

Every element on the schematic grid retains its physical latitude and longitude coordinates. This enables:
- **Automatic Direction & Length Calculation**: Track segment lengths (in miles) can be automatically calculated from physical endpoint coordinates.
- **Accurate Train Kinematics**: Train speeds in the Dispatcher Engine are calculated using physical GPS coordinates rather than schematic grid distances.
- **Viewer GIS Map Alignment**: The [ApexBOS Viewer](VIEWER_README.md) can seamlessly render physical satellite overlays behind schematic tracks.

---

## Interface Overview & Visual Gallery

Below is the visual gallery of the Creator's operational tools:

### Main Editor Canvas (`CreatorMainScreen.png`)

![ApexBOS Creator Main Editor Canvas](images/Creator/CreatorMainScreen.png)

- **Toolbar (Top HUD)**: Single-click tools for saving, loading, georeferencing (`+Map(B)`), radius selection (`MapRad`), element placement (`+Track`, `+Turnout`, `+Signal`, `+Xing`, `+Base`, `+SpecLocos`, `+PTC-Clock`), verification (`Verify(V)`), and simulation (`Crank(K)`).
- **Schematic Canvas**: 24-pixel logical grid with minor and major subdivisions, neighbor-aware resize handles (blue handles are hidden on track sides already connected/snapped to neighbors), smooth `Z`/`X` zooming, multi-head signal heads, and turnout ties.
- **Status & Coordinates Bar (Bottom Footer)**: Shows active placement tool, cursor grid position `(X, Y)`, selection counts, undo/redo depth, `Z/X` zoom state, and operation toasts.

---

### Big Map Georeferencing Modal (`CreatorBigMapGPS.png`)

![ApexBOS Creator Big Map Modal](images/Creator/CreatorBigMapGPS.png)

- **Fullscreen GIS Navigator**: Opened with `'b'` or the `+Map(B)` button.
- **Satellite & Street Layers + On-Demand OSM Overpass Overlays**: Toggle between high-resolution ESRI Aerial Satellite imagery and OpenStreetMap cartography, and fetch live OpenStreetMap railway infrastructure (**`Load Signals`**, **`Load Turnouts`**, **`Load Crossings`**, **`Load Tracks`**, **`OSM: ON/OFF`**) directly into the viewport with status feedback at the bottom of the map frame.
- **Target Pinning & Feature Snapping**: Left-drag to pan; scroll wheel to zoom. Clicking drops a target locator pin (or snaps to a hovered OSM feature with exact coordinates) and updates `Picked GPS: lat, lon`.
- **Define Action**: Pressing `Enter` or clicking `+ Define Element Here` opens the element selection menu.

---

### Element Type Selector (`CreatorElementTypeSelector.png`)

![ApexBOS Creator Element Type Selector](images/Creator/CreatorElementTypeSelector.png)

- **Numbered Palette**: Quick numeric selection (`1` for Track, `2` for Turnout, `3` for Signal, `4` for Grade Crossing, `5` for Base Station, etc.).
- **Automatic Coordinates Seeding**: Instantiates the selected element directly on the dispatcher canvas with the exact GPS coordinates captured from the map.

---

### In-Place Property Editor (`CreatorInplaceEditor.png`)

![ApexBOS Creator In-Place Property Editor](images/Creator/CreatorInplaceEditor.png)

- **Floating Inspector Window**: Double-clicking or selecting an element opens its in-place property table with full `ui_text_editor.py` cursor editing and key repeat.
- **Field Editing**: Adjust Element ID, Display Label, Orientation, Length (Miles), WIU Address, **alphanumeric Base Station `Radio ID (Node ID)`**, Bit Offsets, and mutual Signal $\leftrightarrow$ Turnout guards without leaving the canvas.
- **GPS Verification**: Includes a direct button to inspect or fine-tune GPS coordinates on a localized map inset.

---

### Related Element Hover Highlighting (`CreatorRelatedElementsHover.png`)

![ApexBOS Creator Related Elements Hover](images/Creator/CreatorRelatedElementsHover.png)

- **Interactive Visual Debugger**: Holding `Shift` while hovering the mouse over any element illuminates its entire relational topology:
  - **Tracks**: Shows neighboring tracks in green and parallel tracks in gray.
  - **Signals**: Shows governed/protected block in green and rear approach block in yellow.
  - **Turnouts**: Shows common leg in yellow, normal tangent leg in green, reverse diverging leg in blue/magenta, and guarding signals with leader lines and pulsing rings.
  *(Normal hover without `Shift` displays standard element tooltip metadata without cluttering the canvas).*

---

### Simulation & Verification Studio (`CreatorSimulationVerification.png`)

![ApexBOS Creator Simulation & Verification](images/Creator/CreatorSimulationVerification.png)

- **Sim / Crank Mode**: Interactive simulation mode toggled via `Sim/Crank` HUD button. Clicking elements directly cycles signal aspects, switch points, and track occupancy.
- **Turn All Signals to Stop (`All Stop(S)` / `'S'`)**: Instantly turns every signal across the layout to Red (Stop), triggering restrictive drop notifications and running engine simulation passes.
- **Crank Engine (`'k'`)**: Simulates live dispatcher rules directly inside the Creator. Signals transition between Stop, Approach, and Clear; turnouts swing between Normal and Reverse; and authorized green routes light up along cleared blocks.
- **Verification Audit (`'v'`) & Interactive Error Highlights**: Evaluates the network for missing connections, unreferenced signals, turnout guard mismatches, and orphan tracks. Hovering any error row in the Verification Report points an arrow straight to the affected layout element, and clicking any error centers the viewport and flashes 3-second concentric highlight rings around it.

---

### WIU / CTC Discovery Auto-Import Prompt (`CreatorWiuDiscoveryPrompt.png`)

![ApexBOS Creator WIU / CTC Discovery Auto-Import Prompt](images/Creator/CreatorWiuDiscoveryPrompt.png)

- **Automatic Layout-Tied Discovery Check**: Whenever you open or load a layout in **ApexBOS Creator**, it automatically checks for a matching `<layout_stem>_wiu_discovery.json` exported from [ApexBOS Viewer](VIEWER_README.md)'s Research Mode (`T` / `P`).
- **One-Click Ground-Truth Incorporation**: Lists discovered and `[CONFIRMED]` ground-truth WIU IDs, CTC `CP` addresses, and bit offsets (`sig_bit_offset`, `cmd_bit_offset`, `occ_bit_offset`). Press `Y` / `Enter` (**`Incorporate into Layout`**) to apply the confirmed telemetry bindings cleanly onto your schematic elements, or `N` / `Esc` (**`Skip`**) to leave the layout untouched.

---

## GPS-Driven Layout Authoring Tutorial

The **GPS-Driven Authoring Technique** is the fastest and most accurate way to create prototypical railway layouts in ApexBOS.

### Concept: Grounding Schematics in Real Geography

Rather than arbitrarily placing tracks on an empty canvas and later attempting to match them to field equipment, the operator works directly from physical rail alignments:
1. Locate the physical railroad interlocking or corridor on aerial satellite imagery.
2. Select the key track components (switches, signals, crossings) directly from the imagery.
3. The Creator automatically projects physical latitude/longitude positions onto the schematic grid while maintaining topological proportions.

### Step-by-Step Walkthrough: Building a Simple Interlocking

Let us construct a standard single-track mainline diverging into a passing siding via a power turnout with governing signals:

#### Step 1: Open the Big Map
1. Launch ApexBOSCreator:
   ```bash
   python ApexBOSCreator.py
   ```
2. Press `B` on your keyboard (or click `+Map(B)` on the top toolbar).
3. The **Big Map** modal appears, displaying aerial imagery.

#### Step 2: Locate the Physical Railway Junction
1. Left-click and drag to pan across the territory (e.g. following a Union Pacific or BNSF mainline corridor).
2. Rotate the mouse scroll wheel to zoom in to rail level (Zoom 15–17).
3. Click the `Map: Street / Satellite` button to toggle imagery if track details or switch frogs are obscured.

#### Step 3: Pick and Define the Power Turnout
1. Click the crosshair cursor directly on the physical switch points (where the turnout splits).
2. The coordinate banner updates: `Picked GPS: 34.123456, -118.654321 ➔ Estimated Grid: (0, 0)`.
3. Click `+ Define Element Here (Enter)` or press `Enter`.
4. The Element Selector menu opens. Press `2` (Turnout / Switch).
5. *Result*: The modal closes, the canvas centers on grid `(0, 0)`, and a new Turnout `W1` is instantiated with its physical GPS pre-populated.

#### Step 4: Define the West Mainline Track
1. Press `B` to re-open the Big Map.
2. Pan slightly west along the mainline track (~0.5 miles).
3. Click the track center line and press `Enter`.
4. In the Element Selector, press `1` (Track Segment).
5. *Result*: A new Track segment `T1` is instantiated west of the switch.

#### Step 5: Define the East Mainline and Siding Tracks
1. Press `B`, pan slightly east along the tangent mainline, click, and press `Enter` $\rightarrow$ `1` (Track `T2`).
2. Press `B`, pan slightly northeast along the diverging siding, click, and press `Enter` $\rightarrow$ `1` (Track `T3`).

#### Step 6: Define Governing Signals
1. Press `B`, click on the physical signal mast governing eastward moves into the turnout, and press `Enter` $\rightarrow$ `3` (Signal `S1`).
2. Repeat for the two signals governing westward moves off the mainline (`S2`) and siding (`S3`).

#### Step 7: Auto-Wire Topology with the Assistant
1. On the schematic canvas, press `Ctrl+A` (or drag a box selection) to select all placed elements.
2. Press `A` (Topology Assistant).
3. The Topology Assistant automatically analyzes relative orientations and connects:
   - `W1` Common Leg $\rightarrow$ `T1`
   - `W1` Normal Leg $\rightarrow$ `T2`
   - `W1` Reverse Leg $\rightarrow$ `T3`
   - `S1` Protects $\rightarrow$ `W1`, Rear $\rightarrow$ `T1`
4. Press `K` (Crank Engine). The interlocking immediately simulates, showing green authorized routes and valid signal aspects!

### Adjusting Map View Radius & Estimated Grid Scale

The scale relationship between physical GPS miles and schematic grid units is governed by the `MapRad` setting:
- Click `MapRad:Nmi` on the toolbar (or press `Rad -` / `Rad +` inside the Big Map).
- Selecting smaller radii ($0.25\text{ mi} - 1.0\text{ mi}$) expands dense interlocking switches over wider grid areas.
- Selecting larger radii ($10\text{ mi} - 50\text{ mi}$) condenses multi-subdivision corridors onto a single dispatching board.

---

## Schematic Editing & Track Geometry Engine

### Placement Tools (Tracks, Turnouts, Signals, Crossings, Base Stations)

Elements can also be placed manually using the top toolbar buttons or numeric keys:

| Key | Tool | Schema Element | Description & Placement Mechanics |
| :---: | :--- | :--- | :--- |
| `1` | **Track** | `track` | Click and drag across the canvas to draw tangent or 45-degree track segments. |
| `2` | **Turnout** | `turnout` | Click to place switch points. Automatically aligns common and diverging legs. |
| `3` | **Signal** | `signal` | Click adjacent to track to place mast. Direction arrows indicate governed route. |
| `4` | **Crossing** | `crossing` | Click to place grade crossing island circuit across highway intersections. |
| `5` | **Base Station**| `base` | Places 220 MHz base radio tower for RF coverage monitoring. |
| `6` | **Station** | `station` | Places passenger platform or station stop marker. |
| `7` | **Bridge** | `bridge` | Places truss bridge or viaduct decorative symbol over water/canyons. |
| `8` | **Diamond** | `diamond` | Places non-interlocked rail crossing diamond. |
| `9` | **Label** | `label` | Places customizable text banner, milepost, or control point name. |
| `0` | **Track Jump** | `track_jump` | Places broken-line track connector for layout jumps across screen edges. |
| Toolbar | **`+EMP`** | `emp_panel` | Adds the **EMP Monitor Panel** to the layout. **To monitor non-private EMP messages in the Viewer, this panel must be added to your layout.** Built-in censorship permanently blocks private/crew EMP messages and redacts personal names. |

### 1-Cell Gapless Track Welding & 45-Degree Geometry

- **Magnetic Snapping**: Dragging a track endpoint within 1 grid cell of another track endpoint automatically welds them into a continuous circuit.
- **Prototypical Angles**: Diagonal track movements strictly adhere to 45-degree angles (`NE`, `NW`, `SE`, `SW`), preserving authentic railroad board aesthetics.

### Track Splitting (`'p'`) & Handle-Based Reshaping

- **Splitting Blocks (`'p'`)**: Select any track segment and press `'p'` (or click **Split(P)**). The track splits at its midpoint into two connected segments (`T1_A` and `T1_B`), ideal for inserting intermediate signals or crossovers.
- **Endpoint Handles**: Clicking a track segment reveals cyan endpoint handles (`COLOR_HANDLE`). Dragging a handle moves that end while keeping the opposite end pinned.

### Multi-Selection, Box Selection & Bulk Movement

- **Box Selection**: Left-click and drag across an empty area of the canvas to draw a selection rectangle.
- **Bulk Dragging**: Click and drag any selected element to move the entire interlocking as a unified block without breaking internal connections.

---

## Topology Assistant & Connection Wiring

The Creator ensures layouts function as unified electrical networks rather than isolated visual drawings.

### Automatic Adjacency Suggestion (`'a'`)

Selecting one or more elements and pressing `'a'` triggers `LayoutTopologyAssistant.auto_suggest_connections`:
- Evaluates spatial proximity, directional vectors, and endpoint alignment.
- Binds neighboring tracks into bidirectional adjacency lists (`neighbors: { "E": ["T2"], "W": ["T0"] }`).
- Sets common, normal, and reverse switch legs.

### Turnout Common, Normal & Reverse Route Binding

Turnout routing defines train paths through junctions:
- **Common Neighbor**: The single track feeding the points of the switch.
- **Normal Neighbor**: The straight/tangent route continuation (active when switch is Normal).
- **Reverse Neighbor**: The diverging route continuation (active when switch is Reverse).

### Signal Governance, Protected & Rear Block Correlation

Signals govern movements across specific track blocks:
- **Protected Element**: The block immediately in advance of the signal head. If occupied, signal displays Stop (`red`).
- **Rear Element**: The approach block preceding the signal mast. Used by the Dispatcher Engine to project stopping headway and train progression.

---

## Related Elements Hover & Attribute Visualization

To eliminate guesswork when inspecting complex junctions, the Creator incorporates real-time relationship highlighting activated by holding the **`Shift`** key while hovering over an element:

> [!NOTE]
> **Shift Key Requirement**: Visual relationship lines, leader callouts, and target reticles appear **only when holding the `Shift` key** while hovering over a track, signal, or turnout. Normal hovering without `Shift` displays the standard compact element information tooltip (ID, display name, WIU address, and RSSI) to keep the canvas clean during authoring.

```
        [ Shift + Hovering Cursor Over Turnout W1 ]
                         |
         +---------------+---------------+
         |               |               |
         v               v               v
  Common Leg (T3)  Normal Leg (T2) Reverse Leg (T1)
  [Yellow Leader]  [Green Leader]  [Blue Leader]
         |               |               |
         +---------------+---------------+
                         |
                         v
                Guarding Signals (S2, S3, S4, S5)
                [Cyan Rings & Connecting Lines]
```

### Track Element Hover: Neighbors & Parallel Tracks
- **Green Outline**: Highlights adjacent connecting neighbor tracks (`E`, `W`, `N`, `S`).
- **Gray Outline**: Highlights designated parallel mainline tracks used for siding correlation.

### Signal Element Hover: Protected vs. Rear Blocks
- **Green Outline**: Highlights the protected forward track block.
- **Yellow Outline**: Highlights the rear approach track block.

### Turnout Element Hover: Common, Normal, Reverse & Guard Signals
- **Yellow Outline & Leader Line**: Highlights the common entry track leg.
- **Green Outline & Leader Line**: Highlights the normal tangent track leg.
- **Blue/Magenta Outline & Leader Line**: Highlights the reverse diverging track leg.
- **Cyan Pulsing Rings**: Highlights all signals guarding movements across the switch points.

### Graphical Element Attribute Indicators (Attrs Toggle)

The Creator includes an on-demand graphical attribute overlay that renders a structured colored dotted line directly above each physical layout element (`Tracks`, `Turnouts`, `Signals`, `Crossings`, `Base Stations`, `Stations`, `Bridges`, `Diamonds`, and `Track Jumps`).

#### Toggling the Attribute Display
- **HUD Toolbar Button**: Click the **`Attrs(On)` / `Attrs(Off)`** button in Group 6 (*View & Logic Toggles*) on the top toolbar. When active, the button highlights with an active blue background `(45, 105, 155)`.
- **Keyboard Shortcut**: Press **`T`** while working in the canvas.
- **Status Toast Feedback**: Toggling the feature displays an instant confirmation toast in the status bar:
  - Enabled: `Element Attributes: ON (●WIU ●CTC_ID ●Rules ●GPS ●Occ)`
  - Disabled: `Element Attributes: OFF`
- **Zero Overhead When Disabled**: Because evaluating attributes across large layouts (e.g. 500+ track segments and interlockings) requires numerous property queries, attribute determination and drawing are completely bypassed when the toggle is off.

#### Dot Layout & Slot Positions
Above each layout element, up to five colored dots are rendered in a horizontal dotted line. The dots occupy five fixed horizontal slots centered above the element:

```
    [Slot 0]      [Slot 1]      [Slot 2]      [Slot 3]      [Slot 4]
       ●             ●             ●             ●             ●
     Green        Orange        Purple         Cyan           Red
    (WIU ID)     (CTC ID)       (Rules)        (GPS)         (Occ)
```

| Slot Index | Color | RGB Value | Attribute Checked | Description |
|:---:|:---:|:---:|:---:|:---|
| **0** | **Green** | `(40, 220, 80)` | **WIU ID Defined** | Element has a Wayside Interface Unit address (`wiu_id`) defined (or `radio_id` for base stations). |
| **1** | **Orange** | `(255, 145, 0)` | **CTC ID Defined** | Element has an assigned Centralized Traffic Control identifier (`ctc_id`, e.g. `UP.0201.20`). |
| **2** | **Purple** | `(185, 80, 245)` | **CTC Rules Defined** | Element has CTC interlocking rules assigned (`ctc_rules`, e.g. `K11` or `!K12`). |
| **3** | **Cyan** | `(0, 230, 255)` | **GPS Defined** | Element has real-world geographic coordinates (`gps` `[latitude, longitude]`) defined. |
| **4** | **Red** | `(245, 50, 50)` | **Occupancy Defined** | Element has hardware track occupancy tracking configured (`has_occ_bit` or `occ_bit_offset`). |

#### Blank Slot Behavior
If an element is missing an attribute, its corresponding dot position is left **blank** rather than shifting adjacent dots. This maintains a fixed, columnar alignment across all elements on the canvas:
- **Fully Configured Element**: `● ● ● ● ●` (All 5 dots present).
- **Track with WIU & Occupancy Only**: `●       ●` (Green at Slot 0, blank at 1, 2, 3, Red at Slot 4).
- **Element with GPS Coordinates Only**: `      ●   ` (Blank at 0, 1, 2, Cyan at Slot 3, blank at 4).
- **Turnout with WIU, CTC ID & Rules**: `● ● ●     ` (Green at 0, Orange at 1, Purple at 2, blank at 3, 4).
- **Bare / Unassigned Track**: No dots drawn (all 5 slots blank).

#### Dynamic Vertical Positioning
The dotted line automatically adjusts its vertical position so it never collides with labels, track lines, or train badges:
- **Elements with Top Labels**: Floats cleanly above the element's label text (`lbl_y - 5px`).
- **Elements with Bottom/Side Labels (or Labels Hidden)**: Positioned directly above the physical element body (`sy - offset`).
- **Occupied Tracks with Top Train Badges**: When a train occupancy badge is drawn above the track (`lpos != "top"`), the attribute dots float above the top of the train badge.

#### Contextual Hover Inspection
In addition to the visual dotted overlay, hovering the mouse cursor over any layout element presents an expanded tooltip containing all configured attributes:
```
ID: T1 | 'Main 1' | WIU: 1001 | CTC: UP.1001.01 | Rules: K11 | GPS: (34.0522, -118.2437) | OccBit: 3 | RSSI Avg: -72.4 dBm
```

---

## In-Place Property Editor & WIU Assignment

Double-clicking any element (or pressing `Enter`) opens the In-Place Property Editor:

### Editing Element Properties
- **ID, Display Label & Relative Font Sizing (`<fn±N>`)**: Assign canonical IDs (e.g. `CP_NEVADA_1`) and dispatcher display names. Embed `<fn+N>` or `<fn-N>` inside any label (e.g. `<fn+6>Main Yard` or `<fn-2>Spur`) to scale its font size relative to the base font in both Creator and Viewer. Signals also display directional orientation arrows at high zoom.
- **Smart Non-Occluding Panel Placement**: Automatically positions the floating In-Place Property Editor so it avoids covering the edited element or its directly referenced neighbors, and caches rendered glyphs (`_CachedFont`) for smooth dragging and panning.
- **Modifier-Key Field Picking (`Ctrl` / `Shift` Click) & Swap (`Protects <-> Rear`)**: Click track/element IDs directly on the canvas using `Ctrl` / `Shift` modifiers to populate pickable relation fields without typing, and click **Swap** (`swap_pr`) on signals to swap `Protects` and `Rear` blocks cleanly.
- **Last-GPS Pick Reuse (`Use Last GPS`) & Auto Bit-Offset Suggestions**: Reuses your most recent map/element GPS pick across elements, automatically suggests contiguous `sig_bit_offset` / `cmd_bit_offset` / `occ_bit_offset` slots per WIU, and supports crossing DTMF tone configuration fields.
- **Orientation**: Sets track compass heading (`E-W`, `N-S`, `NE-SW`, `NW-SE`).
- **Length in Miles**: Physical segment length used for train speed calculation.

### Wayside Interface Unit (WIU ID), Banc RF Hints & Layout Discovery Auto-Import
- Assigns the 24-bit Wayside Interface Unit (WIU) hardware address and optional `Railroads` (`RRName:ID`) tags for multi-railroad discovery filtering.
- Multiple signals and switches can share the same WIU ID to emulate integrated field controller bungalows.
- When opening or loading a layout, Creator automatically checks for a matching layout-tied `<layout_stem>_wiu_discovery.json` exported from Viewer/Engine and displays the **WIU / CTC Discovery File Found** prompt (shown in [`CreatorWiuDiscoveryPrompt.png`](#wiu--ctc-discovery-auto-import-prompt-creatorwiudiscoverypromptpng)) to review `[CONFIRMED]` WIUs, CTC `CP` addresses, switch alignments, and bit offsets, letting you merge them in one click (`Incorporate into Layout (Y / Enter)`) or skip (`N / Esc`).
- When syncing WIU records from **ApexBOSBanc**, unlocated WIUs are automatically enriched with anonymized multi-SDR RF location estimates (`est_gps`, containment radius, and confidence from `rf_localizer.py`) without ever overwriting verified ground-truth GPS coordinates.

### Multi-Address CTC IDs, CTC Rules & Out-of-Service (`; Z...`) Clauses
- **Multiple `ctc_id` Addresses**: Enter one or more comma-separated CTC station/element addresses (matched against `config/ctc_rules.json` EMP packets or 900 MHz ATCS packets).
- **`ctc_rules` Syntax**: Supports boolean expressions (`OR`, `AND`, `AND/OR`, `NOT`, parentheses, commas) with direction-aware bit tokens (bit order defaults to **`LSB-LT`** / LSB transmitted first; prefix **`LSB-RT:`** for LSB transmitted last):
  - `K<n>`: Matches Indication (`K`) packets only.
  - `C<n>`: Matches Command (`C`) packets only.
  - Bare integers (e.g. `11`, `25`): Wildcard bit numbers matching **both** `K` and `C` packets.
  - `; Z<expr>`: Trailing Out-of-Service (OOS) clause (evaluated on `K` packets only) that renders tracks as dotted white-and-red segments with a centered `OOS` badge.
- **PTC Priority Over CTC**: Elements configured with both a 220 MHz `wiu_id` and `ctc_rules` prioritize live PTC telemetry and automatically fall back to CTC if PTC goes stale.

### Bit Offsets: Signal Aspects, Switch Alignment & Track Occupancy
- **`sig_bit_offset`**: Starting bit offset in the WIU status word for decoding 5-bit signal aspect codes.
- **`cmd_bit_offset`**: Starting bit offset for 2-bit switch position verification (`01` Normal, `10` Reverse).
- **`occ_bit_offset`**: Bit index for direct hardware track circuit occupancy.

---

## Simulation, Verification & Packet Playback

### Sim Mode & Turn All Signals to Stop (`All Stop(S)` / `'S'`)

Clicking `Sim/Crank` in the HUD switches the Creator into simulation mode, allowing authors to manually test interlockings, route permissions, and train detection logic:
- **Click Elements to Toggle Physical State**:
  - **Tracks**: Cycles through 4 states: Clear $\rightarrow$ Occupied (Eastbound) $\rightarrow$ **Out of Service (`OOS`, dotted white/red + centered `OOS` badge)** $\rightarrow$ Clear.
  - **Turnouts**: Toggles Normal (0) -> Reverse (1) -> Occupied.
  - **Signals**: Cycles aspects (Clear/Green -> Approach/Yellow -> Flashing Yellow -> Stop/Red -> MOW/Magenta -> Dark).
- **Turn All Signals to Stop (`All Stop(S)` / `'S'`)**:
  - In `Sim/Crank` mode, a red **`All Stop(S)`** button appears in the primary HUD toolbar (also mapped to keyboard shortcut **`'S'`**).
  - Clicking this button instantly sets **every signal across the entire layout to Stop (Red)**.
  - Permissive signals that drop to restrictive Stop aspects automatically record drop timestamps and notify the downstream inference engine, followed by an immediate simulation crank. This allows authors and dispatchers to verify emergency all-stop actions, signal drop reactions, and route revocations across complex plant interlockings with a single click.

### The Crank Engine Simulation (`'k'`)

Pressing `'k'` (or clicking `Crank(K)`) executes an in-memory instance of the [Dispatcher Engine](ENGINE_README.md) across the active layout:
- Cycles signals through valid aspect sequences.
- Aligns turnouts between Normal and Reverse.
- Illuminates authorized routes with bright green lines to verify signal interlocks.

### Verifying Cleared Green Paths & Route Interlocking

If a green path fails to illuminate when an approach signal clears, the Creator allows immediate diagnosis:
1. Verify the turnout's `common_neighbor`, `normal_neighbor`, and `reverse_neighbor` match adjacent track IDs.
2. Confirm the signal's `protects_element` points to the turnout and `rear_element` points to the approach track.
3. Press `'k'` to re-evaluate the circuit until the complete route lights up green.

### Automated Layout Topology Audit (`'v'`)

Pressing `'v'` (or clicking `Verify(V)`) runs the automated diagnostic engine, checking for:
- Orphan tracks lacking connections.
- Mismatched turnout leg IDs.
- Unreferenced signal guards.
- Overlapping element coordinates.
- Missing WIU hardware addresses.

### Recorded Packet Stream Playback (`Space`, `[`, `]`)

The Creator can load raw captured packet logs and play them back frame-by-frame:
- `Space`: Pause / Resume telemetry playback.
- `[` / `]`: Step backward and forward across recorded packets to verify that real-world RF telemetry drives layout elements accurately.

---

## Sub-Layout Fragments, Cloud Sync, Merging & Importing

### Saving & Loading Layout Fragments (`Ctrl+F` / `Ctrl+Shift+F`)

Save repetitive track formations (such as standard universal crossovers, passing sidings, or yard ladders) into `frags/`:
- **Save Selection (`Ctrl+Shift+F`)**: Saves selected elements as a reusable `.json` fragment.
- **Load Fragment (`Ctrl+F`)**: Opens the Fragment Picker modal to stamp pre-built interlockings directly onto the canvas.

### ApexBOSBanc Cloud Layout Publishing (`Ctrl+Shift+B`)

Publish authored layouts directly to [ApexBOSBanc](BANC_README.md) servers:
- Authenticates using TOTP credentials.
- Makes the layout immediately accessible to remote Dispatcher Engines and Viewers via the `'o'` cloud loader.

### Merging External Layout Files (`'m'`)

Pressing `'m'` prompts for an external layout file to merge into the current canvas, allowing multiple authors to develop adjacent subdivisions and unite them into a continuous transcontinental mainline.

### Importing Legacy ATCSMonitor Layouts (`Import from ATCS`)

**ApexBOS Creator** includes a Creator-only **`Import from ATCS`** button in the File Operations toolbar (powered by [atcs_converter.py](atcs_converter.py)) to import legacy binary `.lay` layout files created with **Track Builder 3** for **ATCSMonitor** — an older amateur hobbyist railroad monitoring system.

1. **Importing a `.lay` File**:
   - Click **`Import from ATCS`** in the top toolbar. If you have unsaved edits on the current canvas, Creator prompts you to save, discard, or cancel first.
   - Enter or pick the `.lay` file path (autocomplete filters for `.lay` files) and press `Enter`.
   - Creator parses the binary Track Builder 3 layout in under a second and loads the converted schematic directly onto the canvas, marking the layout as unsaved (`Save*`).
2. **What the Converter Extracts Automatically**:
   - **2D Schematic Geometry & Topology**: Decodes the two-layer column-major tile grid (horizontal mainlines, crossovers, diagonal tracks, turnouts with 3-leg normal/reverse bindings, and East/West signal heads), merges collinear tangent runs, and synthesizes short spur stubs for off-edge diverging legs.
   - **Control Point Metadata & Legacy MCP Addresses**: Reads the Wayside Address Table and element records to pre-populate each Control Point's legacy 14-digit ATCS MCP address as an initial `wiu_id` with unique, non-overlapping bit offsets (`sig_bit_offset`, `cmd_bit_offset`, `occ_bit_offset`).
   - **Station & Territory Labels**: Extracts station, yard, milepost, and radio notes as standalone `label` elements aligned to the schematic grid and automatically de-overlapped.
   - **Per-CP Reusable Fragments**: Saves individual Control Point interlockings into `frags/atcs/<layout_name>/` so they can be reused later with `LoadFrag` (`Ctrl+F`).
3. **Assigning WIU IDs & Saving as an ApexBOS Layout**:
   - Because legacy ATCSMonitor MCP addresses differ from 220 MHz Wayside Interface Unit (WIU) addresses, double-click any imported interlocking element (or select elements on the canvas) to open the **In-Place Property Editor** and update `wiu_id` and bit offsets to match your local 220 MHz telemetry nodes.
   - Optionally connect multi-strip line breaks with **Track Jumps (`0`)** and run **Verify (`V`)** to audit connections.
   - Click **`Save`** or **`SaveAs`** (`Ctrl+Shift+S`) to save the finished schematic as a native ApexBOS `.json` layout ready for `ApexBOS.220.py` and `View_ApexBOS.220.py`.
4. **Standalone Command-Line Conversion**:
   You can also batch-convert `.lay` files from the terminal:
   ```bash
   python atcs_converter.py up_yuma_0201_20.lay -o layouts/up_yuma_subdivision.json --frags-dir frags/atcs
   ```

---

## Command-Line Options & Configuration

```bash
python ApexBOSCreator.py --lat 34.1234 --lon -118.6543 --radius 25.0 layouts/my_subdivision.json
```

| Argument | Type | Default | Description |
| :--- | :---: | :---: | :--- |
| `layout` | Positional Path | *None* | Path to layout JSON file to open on startup. |
| `--lat` | Float | `33.0522` | Initial latitude for Big Map centering and GPS proximity sorting. |
| `--lon` | Float | `-110.2400` | Initial longitude for Big Map centering and GPS proximity sorting. |
| `--radius` | Float | `20.0` | Default geographic search radius in miles. |
| `--map-radius` | Float | `0.5` | Layout view radius (miles) visible at 1.0x schematic zoom. |
| `--banc-config`| Path | `config.json` | Path to configuration file containing Banc Cloud credentials. |

---

## Interactive Keyboard & Mouse Reference

### Keyboard Shortcuts

| Key | Context | Action |
| :---: | :--- | :--- |
| `B` | Canvas | **Open Big Map**: Launches fullscreen georeferencing map modal. |
| `1` – `9` | Canvas | **Select Placement Tool**: Activates Track (`1`), Turnout (`2`), Signal (`3`), etc. |
| `0` | Canvas | **Track Jump Tool**: Activates broken-line track connector placement. |
| `A` | Selected Elem | **Topology Assistant**: Auto-wires neighbors and route links. |
| `Z` / `X` | Canvas / Map | **Zoom In / Zoom Out**: Zooms the schematic canvas (or GPS map) in (`Z`) or out (`X`). |
| `P` | Selected Track | **Split Track**: Divides selected track segment into two halves. |
| `T` | Canvas | **Toggle Attribute Indicators**: Toggles visual colored dotted attribute indicators above elements (`Attrs(On)` / `Attrs(Off)`). |
| `R` / `Shift+R` | Selection | **Rotate 45° CW / CCW**: Rotates a single selected track in place, or rotates **multiple selected layout elements** together around their common center of mass (updating positions, track orientations/neighbor directions, turnout legs, signals, and track jumps). |
| `Arrow Keys` | Canvas | **Pan Camera**: Scrolls the schematic viewport smoothly. |
| `Shift+Arrow Keys` | Selection | **Move Selected Element(s)**: Nudges one or more selected elements by 0.5 logical grid units per tap (hold to repeat smoothly) without panning the camera. |
| `K` | Canvas | **Crank Engine**: Runs in-memory DispatcherEngine simulation pass. |
| `S` | Sim/Crank Mode | **All Stop**: Instantly turns all signals across layout to Red/Stop aspect. |
| `V` | Canvas | **Verify Layout**: Runs automated topological and syntax audit. |
| `Ctrl+Z` | Canvas | **Undo**: Reverts last layout edit (up to 50 steps). |
| `Ctrl+Y` / `Ctrl+Shift+Z`| Canvas | **Redo**: Re-applies reverted edit. |
| `Ctrl+S` | Canvas | **Save Layout**: Writes active layout to disk. On a brand-new unnamed layout (`New -> Save`), opens an empty `Save As` prompt requiring an explicit filename. |
| `Ctrl+Shift+S` | Canvas | **Save As**: Opens an empty filename prompt and requires entering a filename (pressing `Enter` while empty keeps the prompt open; `Esc` cancels). |
| `Ctrl+O` | Canvas | **Open Layout**: Prompts to load an existing layout file with live autocomplete suggestions drawn from both **`CWD/*_layout.json`** and **`layouts/*.json`** (excluding `config.json` and `prefs_*`); **double-clicking** any suggested filename loads or saves immediately. Creator also remembers the last edited layout on startup (`P1.layout` / state resume). |
| `Ctrl+F` | Canvas | **Load Fragment**: Opens reusable sub-layout fragment modal. |
| `Ctrl+Shift+F` | Canvas | **Save Fragment**: Saves selected elements as a reusable fragment. |
| `Ctrl+B` | Canvas | **Banc Coverage**: Opens regional cloud station coverage map modal. |
| `Ctrl+Shift+B` | Canvas | **Upload to Banc**: Publishes active layout to Banc Cloud. |
| `M` | Canvas | **Merge Layout**: Merges an external layout into the active canvas. |
| `Space` | Playback | **Play/Pause Playback**: Toggles recorded packet stream playback. |
| `[` / `]` | Playback | **Step Playback**: Steps backward or forward through packet stream. |
| `Home` | Canvas | **Center View**: Centers camera viewport on layout elements. |
| `Esc` | Modal / Editor | **Cancel / Close**: Dismisses active modal, popup, or selection. |

### Mouse Actions

- **Left Click & Drag (Canvas)**: Pans schematic canvas across the screen.
- **Scroll Wheel (Canvas)**: Zooms in and out centered on the mouse cursor.
- **Shift + Scroll Wheel (Selection)**: Rotates a single selected (or hovered) track in place in 45° increments, or—when **multiple layout elements are selected** (via box-select or `Shift + Click`)—rotates the entire group together in 45° increments around their common center of mass (automatically rotating element coordinates, track orientations & neighbor compass keys, turnout orientations/legs, signal directions, and track-jump directions with lossless full-circle stepping).
- **Left Click on Element**: Selects element for dragging, `Shift + Arrow` nudging, or editing (`Shift + Click` toggles multi-selection; dragging on empty canvas box-selects multiple elements).
- **Double Click on Element**: Opens the In-Place Property Editor.
- **Right Click & Drag (Track End)**: Stretches or curves track segment using endpoint handles.
- **Hover on Element**: Displays contextual element identification tooltip (ID, Display Label, WIU ID, Radio Ch, NodeID, CTC ID, CTC Rules, GPS coordinates, Occupancy Bit, RSSI).
- **Shift + Hover on Element**: Displays contextual related-element lines, pulse rings, and relationship callouts (neighbors, normal/reverse legs, protected blocks).
- **Inside Big Map (`B`)**:
  - Left-drag to pan geographic map.
  - Scroll wheel to zoom map tiles.
  - Click to drop target pin at latitude/longitude.
  - Press `Enter` to open Element Type Selector.

---

## What's New in `v26.1220.17` (Since `v26.1210.03`)

- **OpenStreetMap Overpass Infrastructure Overlays (`B` Big Map Picker)**: On-demand **`Load Signals`**, **`Load Turnouts`**, **`Load Crossings`**, and **`Load Tracks`** toolbar buttons query OpenStreetMap railways inside the current map zoom bounds with multi-mirror progress/status messages at the bottom of the map frame and local caching.
- **Special Locos Panel (`+SpecLocos`) & Watchlist Editor**: Add the global Special Locomotives Panel to any layout and manage entries (CTC IDs, aliases, Radio/DPU/HOT IDs, highlight colors) directly inside Creator.
- **Mutual Signal $\leftrightarrow$ Turnout Guard Binding**: Assigning a signal to protect a turnout automatically registers it in the turnout's Guarding Signals list; adding a guarding signal on a turnout reciprocally updates that signal's Protected Turnout and rear track.
- **ATCS `.lay` `K`/`C` Bits, Base Radio IDs, Z-Order & Editing Refinements**: Legacy ATCS converter (`atcs_converter.py`) preserves `K` and `C` bits; Base Station elements support alphanumeric `radio_id` values and background `config/id_names.db` sync; connected track endpoints suppress blue resize boxes; `Z`/`X` zoom cleanly; top UI layers enforce strict Z-order hover/click isolation (Verification Errors rows point on hover and highlight with 3s concentric rings on click); `creator_window_mode` supports `maximized`/`suggested`/`last` launch geometry; and shared `ui_text_editor.py` enables key repeat, click-to-cursor, `Delete`, `Ctrl+A`/`C`/`X`/`V` in element, train, and file prompts.

---

## Summary of Ecosystem Integration Files

- [ApexBOSCreator.py](ApexBOSCreator.py) — Core layout designer and verification studio.
- [atcs_converter.py](atcs_converter.py) — Legacy ATCSMonitor (`.lay`) binary layout importer and fragment converter.
- [itcvl_converter.py](itcvl_converter.py) — ITCVL (`.itcvl`) layout and template converter.
- [View_ApexBOS.220.py](View_ApexBOS.220.py) — Client graphical terminal renderer.
- [dispatcher_engine.py](dispatcher_engine.py) — Core simulation and runtime dispatching engine.
- [train_logic.py](train_logic.py) — Train kinematics, GPS interpolation, and collision detection.
- [VIEWER_README.md](VIEWER_README.md) — Dispatcher Viewer terminal documentation.
- [ENGINE_README.md](ENGINE_README.md) — Dispatcher Engine Host documentation.
- [BANC_README.md](BANC_README.md) — Cloud telemetry storage and layout repository.
- [SPY_README.md](SPY_README.md) — Protocol analyzer and live rule verification terminal.
- [PACKFIG_README.md](PACKFIG_README.md) — Packet disassembler and rule development guide.
- [GRABBER_README.md](GRABBER_README.md) — Physical layer RF demodulation and receiver engine.
