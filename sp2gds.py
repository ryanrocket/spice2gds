import os
import re
import pya

print(pya.Library.library_names())

lib = None
for lib_id in pya.Library.library_ids():
    candidate = pya.Library.library_by_id(lib_id)

    if candidate and candidate.name() == "SG13_dev":
        lib = candidate
        break

print("Resolved library:", lib)

# --- Configuration ---
PDK_LIB_NAME = "SG13_dev" 
CELL_SPACING = 200.0  
SI_MULTIPLIERS = {
    "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3,
    "u": 1e-6, "µ": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15,
}

MOS_PCELLS = {
    "nmos", "pmos", "nmoshv", "pmoshv",
    "rfnmos", "rfpmos", "rfnmoshv", "rfpmoshv",
    "rfmosfet_base",
}

def parse_si_value(value):
    if not isinstance(value, str): return value
    cleaned = value.strip().lower()
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?(?:[e][+-]?\d+)?)\s*([a-zµ]+)?", cleaned)
    if not match: return 0.0
    number = float(match.group(1))
    suffix = match.group(2)
    return number * SI_MULTIPLIERS.get(suffix, 1.0)

def get_pcell_params(line, global_params):
    extracted = {}
    # Tokenize while preserving quoted strings and {braces}
    parts = re.findall(r'''(?:[^\s"'{]+|"[^"]*"|'[^']*'|\{[^}]*\})+''', line)
    for p in parts:
        if '=' in p:
            k, v = p.split('=', 1)
            v_clean = v.strip().strip("{}'\"")
            val_lookup_key = v_clean.lower()
            val = global_params.get(val_lookup_key, v_clean)
            extracted[k.lower()] = parse_si_value(val)
    return extracted

def run_import():
    global lib
    # 1. Layout Context
    cv = pya.CellView.active()
    if cv is None or cv.layout() is None:
        pya.MainWindow.instance().create_layout(0)
        cv = pya.CellView.active()
    
    ly = cv.layout()
    ly.dbu = 0.001

    # choose a top cell safely when there are multiple top cells
    top = None
    try:
        top = ly.top_cell()
    except RuntimeError as ex:
        # KLayout throws RuntimeError when there are multiple top cells
        tops = ly.top_cells() if hasattr(ly, 'top_cells') else []
        top = tops[0] if tops else None
    if top is None:
        top = ly.create_cell("TOP")

    # 2. Library Check
    if lib == None:
        lib = pya.Library.library_by_name(PDK_LIB_NAME)
    if not lib:
        pya.MessageBox.warning("Library Missing", f"Could not find library '{PDK_LIB_NAME}'.", pya.MessageBox.Ok)
        return

    available_pcells = []
    try:
        available_pcells = list(lib.layout().pcell_names())
        print(f"Available PCells in library '{PDK_LIB_NAME}': {available_pcells}")
    except Exception as e:
        print(f"Could not list pcell names: {e}")

    # 3. File Selection
    netlist_path = pya.FileDialog.ask_open_file_name("Choose Netlist", '.', "SPICE (*.spice *.sch)")
    if not netlist_path: return

    # 4. Parsing Logic
    global_params = {}
    devices_to_place = []
    
    with open(netlist_path, 'r') as f:
        content = f.read().replace('\n+', '')
        lines = content.splitlines()

    # --- Device Parsing: Xschem and QUCS ---
    for line in lines:
        l = line.strip()
        l_low = l.lower()
        # .param lines (Xschem, QUCS)
        if l_low.startswith('.param'):
            m = re.findall(r'([\w\d_]+)\s*=\s*([^\s]+)', l_low)
            for name, val in m:
                global_params[name] = val
            continue

        # Xschem MOS: M/XM lines
        if l_low.startswith('xm') or (l_low.startswith('m') and not l_low.startswith('.m')):
            p = get_pcell_params(l, global_params)
            tokens = l_low.split()
            model_name = tokens[-1] if len(tokens) > 0 else ''
            is_pmos = 'pmos' in model_name or model_name.startswith('p')
            if 'nmos' in model_name:
                is_pmos = False
            is_rf = str(p.get('rfmode')) in ['1.0', '1']
            base = 'rfpmos' if is_rf and is_pmos else 'rfnmos' if is_rf else 'pmos' if is_pmos else 'nmos'
            w_total = float(p.get('w', 1e-6))
            fingers = max(1, int(float(p.get('ng', 1))))
            l_val = float(p.get('l', 0.13e-6))
            mult = max(1, int(float(p.get('m', 1))))
            devices_to_place.append({
                'name': base,
                'params': {
                    'w': float(w_total),
                    'l': float(l_val),
                    'ng': int(fingers),
                    'nf': int(fingers),
                    'nx': int(fingers),
                    'm': int(mult)
                }
            })
            continue

        # QUCS/Generic: X lines (subcircuit instances)
        if l_low.startswith('x'):
            # Tokenize, but preserve quoted/curly-brace values
            tokens = re.findall(r'''(?:[^\s"'{]+|"[^"]*"|'[^']*'|\{[^}]*\})+''', l)
            if len(tokens) < 2:
                continue

            # Robust model name extraction: scan tokens from the end and
            # pick the first token that is NOT a key=value parameter.
            model_name = None
            for tok in reversed(tokens[1:]):  # skip instance name at tokens[0]
                if '=' not in tok:
                    model_name = tok.strip("{}'\"")
                    break
            if model_name is None:
                # Fallback: use last token
                model_name = tokens[-1].strip("{}'\"")
            model_name_low = model_name.lower()

            # Only handle known MOS/inductor cells
            if 'sg13_lv_nmos' in model_name_low or 'nmos' in model_name_low:
                is_pmos = False
                is_rf = False
                params_str = ' '.join(tokens)
                rfmode_match = re.search(r'rfmode\s*=\s*([^\s\}]+)', params_str, re.IGNORECASE)
                if rfmode_match:
                    is_rf = rfmode_match.group(1).strip("{}'\"") in ['1', '1.0']
                base = 'rfnmos' if is_rf else 'nmos'
            elif 'sg13_lv_pmos' in model_name_low or 'pmos' in model_name_low:
                is_pmos = True
                is_rf = False
                params_str = ' '.join(tokens)
                rfmode_match = re.search(r'rfmode\s*=\s*([^\s\}]+)', params_str, re.IGNORECASE)
                if rfmode_match:
                    is_rf = rfmode_match.group(1).strip("{}'\"") in ['1', '1.0']
                base = 'rfpmos' if is_rf else 'pmos'
            else:
                # Not a supported device
                continue

            # Parse parameters (key=value pairs, possibly with braces/quotes)
            params = {}
            for t in tokens[1:]:  # skip the instance name
                if '=' in t:
                    k, v = t.split('=', 1)
                    v = v.strip("{}'\"")
                    val = global_params.get(v.lower(), v)
                    params[k.lower()] = parse_si_value(val)

            # Fallback for missing params
            w_total = float(params.get('w', 1e-6))
            fingers = max(1, int(float(params.get('ng', params.get('nf', 1)))))
            l_val = float(params.get('l', 0.13e-6))
            mult = max(1, int(float(params.get('m', 1))))
            devices_to_place.append({
                'name': base,
                'params': {
                    'w': float(w_total),
                    'l': float(l_val),
                    'ng': int(fingers),
                    'nf': int(fingers),
                    'nx': int(fingers),
                    'm': int(mult)
                }
            })
            continue

        # Inductors: L lines (Xschem and QUCS)
        if l_low.startswith('l'):
            # dind -> inductor3 (differential), tind -> inductor2 (spiral)
            p_name = "inductor3" if "dind" in l_low else "inductor2"
            toks = l.split()
            # Try to find L=... or last token as value
            l_target = 0.0
            l_match = re.search(r"L\s*=\s*['\"]?([0-9\.a-zA-Z\-\+\*\/\(\)]+)['\"]?", l, re.IGNORECASE)
            if l_match:
                l_target = parse_si_value(l_match.group(1))
            elif len(toks) >= 4:
                l_target = parse_si_value(toks[-1])
            # Use safe SI geometry defaults (meters)
            w_m = 10e-6
            di_m = 100e-6
            nr = 3.0
            devices_to_place.append({
                'name': p_name, 
                'params': {
                    "w": w_m,
                    "nr_t": nr,
                    "d_i": di_m,
                    "NR": nr,
                    "d": di_m,
                    "DMIN": di_m,
                    "L": float(l_target),
                    "w_um": w_m * 1e6,
                    "d_i_um": di_m * 1e6,
                }
            })
            continue

    # 5. The "Golden" Placement Loop
    x, y = 0, 0
    cols = 4
    if not devices_to_place:
        print("No devices found to place from netlist.")

    for i, dev in enumerate(devices_to_place):
        print(f"Placing device {i+1}/{len(devices_to_place)}: {dev['name']} params={dev['params']}")

        # GET THE DECLARATION FROM THE LIBRARY
        candidate_names = [dev['name']]
        if dev['name'].startswith('rf'):
            candidate_names.append(dev['name'].replace('rf', 'rf_'))
            candidate_names.append(dev['name'].replace('rfn', 'rf_n'))
        else:
            candidate_names.append('rf_' + dev['name'])
            candidate_names.append('rf' + dev['name'])

        pcell_decl = None
        selected_name = None

        # Prefer only names that actually exist in the PDK
        filtered_names = [n for n in candidate_names if not available_pcells or n in available_pcells]
        if not filtered_names:
            # if we have no available_pcells info, keep candidates
            filtered_names = candidate_names

        for n in filtered_names:
            print(f"Trying PCell name '{n}'")
            try:
                pcell_decl = lib.layout().pcell_declaration(n)
            except Exception as e:
                print(f"pcell_declaration call failed for {n}: {e}")
                pcell_decl = None
            if pcell_decl:
                selected_name = n
                break

        if not pcell_decl:
            print(f"Skipping {dev['name']}: Not found in library. Tried {candidate_names}")
            continue

        print(f"Using pcell declaration '{selected_name}'")
        print(f"pcell_decl type: {type(pcell_decl)}")

        # pcell_declaration may return wrapper; unwrap if possible
        actual_decl = pcell_decl
        if hasattr(pcell_decl, '_impl'):
            actual_decl = pcell_decl._impl
        elif hasattr(pcell_decl, 'declaration'):
            try:
                actual_decl = pcell_decl.declaration
                if callable(actual_decl):
                    actual_decl = actual_decl()
            except Exception as e:
                print(f"Unable to unwrap pcell declaration wrapper for {selected_name}: {e}")

        # get parameter names with robust API support
        decl_param_names = []
        if hasattr(actual_decl, 'parameter_names'):
            try:
                decl_param_names = list(actual_decl.parameter_names())
            except Exception as e:
                print(f"parameter_names call failed for {selected_name}: {e}")
                decl_param_names = []
        elif hasattr(actual_decl, 'parameters'):
            try:
                decl_param_names = list(actual_decl.parameters())
            except Exception as e:
                print(f"parameters call failed for {selected_name}: {e}")
                decl_param_names = []
        elif hasattr(actual_decl, 'parameter_declarations'):
            try:
                declarations = actual_decl.parameter_declarations()
                decl_param_names = [p.name() for p in declarations]
            except Exception as e:
                print(f"parameter_declarations call failed for {selected_name}: {e}")
                decl_param_names = []
        elif hasattr(actual_decl, 'named_parameters'):
            try:
                decl_param_names = list(actual_decl.named_parameters())
            except Exception as e:
                print(f"named_parameters call failed for {selected_name}: {e}")
                decl_param_names = []
        else:
            print(f"Could not read parameter names from {selected_name}, object attributes: {dir(actual_decl)[:40]}")

        # fallback for known rfnmos/rfpmos wrapper that may not expose params directly
        if not decl_param_names and selected_name in ['rfnmos', 'rfpmos'] and 'rfmosfet_base' in available_pcells:
            print('Fallback: switching to rfmosfet_base due missing parameter declarations')
            selected_name = 'rfmosfet_base'
            pcell_decl = lib.layout().pcell_declaration('rfmosfet_base')
            actual_decl = pcell_decl._impl if hasattr(pcell_decl, '_impl') else pcell_decl
            if hasattr(actual_decl, 'parameter_declarations'):
                try:
                    declarations = actual_decl.parameter_declarations()
                    decl_param_names = [p.name() for p in declarations]
                except Exception as e:
                    print(f"rfmosfet_base parameter_declarations call failed: {e}")
                    decl_param_names = []

        # Normalize parameter names to lowercase strings for robust matching
        try:
            decl_param_names = [str(n).lower() for n in decl_param_names]
        except Exception as e:
            print(f"Could not normalize decl_param_names for {selected_name}: {e}")

        if not decl_param_names:
            sel_l = str(selected_name).lower()
            if sel_l.startswith('inductor'):
                print(f"WARNING: no parameter names found for {selected_name}; using netlist keys for inductor.")
                decl_param_names = list(dev['params'].keys())
            else:
                print(f"WARNING: no parameter names found for {selected_name}; using generic known names.")
                decl_param_names = ['w', 'l', 'ng', 'nf', 'nx', 'nfinger', 'm', 'mult', 'width', 'length']

        print(f"pcell params: {decl_param_names}")

        mapped_params = {}
        for k, v in dev['params'].items():
            if k in decl_param_names:
                mapped_params[k] = v
            elif k == 'ng' and 'nf' in decl_param_names:
                mapped_params['nf'] = v
            elif k == 'ng' and 'nx' in decl_param_names:
                mapped_params['nx'] = v
            elif k == 'ng' and 'ng' in decl_param_names:
                mapped_params['ng'] = v
            elif k == 'ng' and 'nfinger' in decl_param_names:
                mapped_params['nfinger'] = v
            elif k == 'm' and 'mult' in decl_param_names:
                mapped_params['mult'] = v
            elif k == 'w' and 'width' in decl_param_names:
                mapped_params['width'] = v
            elif k == 'l' and 'length' in decl_param_names:
                mapped_params['length'] = v

        # Inductor alias expansion when parameter names are not introspectable.
        if str(selected_name).lower().startswith('inductor'):
            if 'nr_t' in dev['params']:
                mapped_params.setdefault('nr_t', dev['params']['nr_t'])
                mapped_params.setdefault('NR', dev['params']['nr_t'])
            if 'd_i' in dev['params']:
                mapped_params.setdefault('d_i', dev['params']['d_i'])
                mapped_params.setdefault('d', dev['params']['d_i'])
                mapped_params.setdefault('DMIN', dev['params']['d_i'])
            if 'L' in dev['params']:
                mapped_params.setdefault('L', dev['params']['L'])
            # Additional aliases often used by pycell wrappers
            if 'w' in dev['params']:
                mapped_params.setdefault('width', dev['params']['w'])
                mapped_params.setdefault('W', dev['params']['w'])
            if 'w_um' in dev['params']:
                mapped_params.setdefault('w_um', dev['params']['w_um'])
            if 'd_i_um' in dev['params']:
                mapped_params.setdefault('d_i_um', dev['params']['d_i_um'])

            # Clamp suspicious values to prevent huge overflow rectangles.
            for k in ['w', 'width', 'W', 'd_i', 'd', 'DMIN']:
                if k in mapped_params and float(mapped_params[k]) > 1e-3:
                    print(f"WARNING: inductor {k}={mapped_params[k]} too large for meters; converting um->m")
                    mapped_params[k] = float(mapped_params[k]) * 1e-6

        if not mapped_params:
            # Wrapper fallback: use conservative MOS aliases and avoid 'ng'-only payload.
            w = float(dev['params'].get('w', 1e-6))
            l = float(dev['params'].get('l', 0.13e-6))
            ng = int(dev['params'].get('ng', 1))
            m = int(dev['params'].get('m', 1))
            mapped_params = {
                'w': w,
                'l': l,
                'ng': ng,
                'nf': ng,
                'nx': ng,
                'nfinger': ng,
                'm': m,
                'mult': m,
            }
            # Add uppercase aliases for common parameter names to increase compatibility
            for key in list(mapped_params.keys()):
                mapped_params.setdefault(key.upper(), mapped_params[key])

        # Safety guard against accidental overscaled geometry values (MOS only).
        if str(selected_name).lower() in MOS_PCELLS:
            w_key = 'w' if 'w' in mapped_params else ('width' if 'width' in mapped_params else None)
            l_key = 'l' if 'l' in mapped_params else ('length' if 'length' in mapped_params else None)
            w_val = mapped_params.get(w_key) if w_key else None
            l_val = mapped_params.get(l_key) if l_key else None
            if w_val is not None and l_val is not None and (w_val > 1e-3 or l_val > 1e-3):
                print(f"WARNING: suspiciously large MOS dimensions in meters: w={w_val} l={l_val}. Converting from um to m.")
                mapped_params[w_key] = float(w_val) * 1e-6
                mapped_params[l_key] = float(l_val) * 1e-6

        # Use the library PCell ID when calling add_pcell_variant(lib, ...).
        # Passing a local registered ID here can dispatch to the wrong PCell.
        try:
            lib_pcell_id = lib.layout().pcell_id(selected_name)
            if lib_pcell_id is None or int(lib_pcell_id) < 0:
                print(f"Invalid library pcell_id for {selected_name}: {lib_pcell_id}")
                continue
        except Exception as e:
            print(f"pcell_id lookup failed for {selected_name}: {e}")
            continue

        # CREATE THE SPECIFIC VARIANT
        try:
            print(f"add_pcell_variant: library={PDK_LIB_NAME}, lib_pcell_id={lib_pcell_id}, params={mapped_params}")
            pcell_var_id = ly.add_pcell_variant(lib, lib_pcell_id, mapped_params)
            print(f"  => pcell_var_id={pcell_var_id}")
            if pcell_var_id is None:
                print(f"add_pcell_variant returned None for {selected_name}")
                continue

            # INSERT
            trans = pya.DTrans(pya.DVector(x, y))
            try:
                top.insert(pya.DCellInstArray(pcell_var_id, trans))
            except Exception as e:
                print(f"Insert failed for {selected_name} variant {pcell_var_id}: {e}")
                continue

            # GRID LOGIC
            x += CELL_SPACING
            if (i + 1) % cols == 0:
                x = 0
                y += CELL_SPACING

        except Exception as e:
            print(f"Failed to instantiate {selected_name} with params {mapped_params}: {e}")

    # If there were no devices, preserve friendly message
    try:
        mw = pya.MainWindow.instance()
        if mw and mw.current_view():
            mw.current_view().zoom_fit()
    except Exception as e:
        print(f"Zoom fit skipped: {e}")
    print(f"Done. Attempted placements: {len(devices_to_place)}.")

run_import()
