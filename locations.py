import re


VALID_LOCATIONS = [
    "Abuja Jabi Office", "Abuja Base Office", "Agge Houseboat", "Agge Vessels", "Aggu Flow-Station",
    "Akamkpa, Calabar", "Asemoku Jetty", "Beneku Flow-Station", "Bogel Base", "Eket",
    "Green, White House Eket", "Iko Town", "LPG, Kwale", "Lube Oil, Kwale", "Marine Vessels",
    "MudPlant Elele, PHC", "Ndoni Jetty", "Obudu", "Oguali Flow Station", "Omagwa Base (OFS)",
    "Port Harcourt Warehouse", "Seepco Base", "SPFL",
    "Three Century, Kwale", "Aerosphere, Lagos Airport", "Victoria Island, Lagos", "Warri Base",
    "Well Sites", "Wildlife, Calabar", "Enyi (Anambra)", "FHN Warri", "Gombe Base", "OML 26",
    "R.O Plant Sangotedo, Lagos",
    
    "Nouakchott", "Akjoujt", "Zouerate", "Mauritania",
    
    "Block 5 - 73 East Avenue", "India",
    
    "Congo", "Guinea", "Sierra Leone", "Nigeria",
    
    "Rig 1", "Rig 2", "Rig 3", "Rig 4", "Rig 5", "Rig 6", "Rig 7", "Rig 8", "Rig 9", "Rig 10",
    "Rig 11", "Rig 12", "Rig 13", "Rig 14", "Rig 15", "Rig 16", "Rig 17", "Rig 18", "Rig 19",
    "Rig 20", "Rig 21", "Rig 22", "Rig 23", "Rig 24", "Rig 25"
]

OFFICE_BUILDINGS = {
    "Victoria Island, Lagos": [
        "121", "165", "1C", "203", "204", "205", "211B", "212B", "215", "217", "218", "220", "225", "229",
        "235 / RIO Plaza", "244", "247", "249", "250", "252A", "252B", "252C", "252E", "258A", "258B", "263", "264",
        "264A", "264B", "265A", "265B", "266", "266A", "266B", "292B", "Aya Residence", "Aya Tower",
        "Cecilia Court - A", "Cecilia Court - B", "Continental", "Golden House", "Insim Twin Towers", "Laila Tower",
        "Lavender Court", "Mary Bassey", "Mike 1", "Mike 2", "Mike 3", "Mike 4", "OML 13A", "OML 13B",
        "Oniru 4 & 5", "Oniru 8C", "Surveyors Tower", "Unitrust", "VMP", "White House",
    ],
    "SPFL": ["Base Site", "C300 Site", "CPP Site", "LNG Site", "RORO Jetty Site", "WTP Site"],
}

BUILDING_ALIASES = {"rio plaza": "235 / RIO Plaza", "235": "235 / RIO Plaza", "whitehouse": "White House",
                    "isim tower": "Insim Twin Towers", "insim": "Insim Twin Towers", "roro": "RORO Jetty Site"}

def canonical_building(building: str, office: str = None):
    text = re.sub(r"\s+", " ", str(building or "")).strip().lower()
    if not text:
        return None, None
    offices = [office] if office in OFFICE_BUILDINGS else list(OFFICE_BUILDINGS)
    for o in offices:
        for b in OFFICE_BUILDINGS[o]:
            if text in (b.lower(), b.lower().replace(" site", "")):
                return o, b
    alias = BUILDING_ALIASES.get(text)
    for o in offices:
        if alias in OFFICE_BUILDINGS[o]:
            return o, alias
    return None, None

def resolve_office_from_building(building: str) -> str:
    if not building:
        return None
    b_clean = str(building).strip().lower()
    office, _ = canonical_building(building)
    if office:
        return office
    
    lagos_buildings = [
        "205", "264a", "264b", "235", "rio plaza", "215", "252e", "oml 13a", "oml 13b",
        "203", "unitrust", "266", "211b", "212b", "247", "258b", "250", "whitehouse",
        "white house", "244", "249", "217", "252b", "258a", "292b", "surveyors tower",
        "252a", "laila tower", "229", "continental", "204", "oniru 8c", "mary bassey",
        "165", "aya tower", "vmp", "263", "lavender court", "225", "1c", "218",
        "cecilia court - a", "mike 1", "264", "266a", "266b", "265a", "265b",
        "cecilia court - b", "mike 2", "golden house", "mike 3", "252c", "mike 4",
        "oniru 4 & 5", "121", "220", "aya residence", "isim tower", "insim twin towers"
    ]
    mauritania_buildings = ["nouakchott", "akjoujt", "zouerate"]
    india_buildings = ["block 5", "73 east avenue"]
    
    if any(x in b_clean for x in lagos_buildings):
        return "Victoria Island, Lagos"
    if any(x in b_clean for x in mauritania_buildings):
        return "Mauritania"
    if any(x in b_clean for x in india_buildings):
        return "India"
    return None

def match_location(office_loc: str) -> str:
    if not office_loc:
        return None
    office_loc_clean = office_loc.strip().lower()
    if office_loc_clean in ("lagos", "vi", "victoria island"):
        return "Victoria Island, Lagos"
    if office_loc_clean in ("spfl vessels", "spfl, ikot abasi", "spfl ftz", "ikot abasi"):
        return "SPFL"
    for loc in VALID_LOCATIONS:
        if loc.lower() == office_loc_clean:
            return loc
    for loc in VALID_LOCATIONS:
        loc_clean = loc.lower()
        if office_loc_clean in loc_clean or loc_clean in office_loc_clean:
            return loc
    words = set(re.findall(r'\w+', office_loc_clean))
    words = {w for w in words if len(w) >= 3}
    best_loc = None
    best_score = 0
    for loc in VALID_LOCATIONS:
        loc_clean = loc.lower()
        loc_words = set(re.findall(r'\w+', loc_clean))
        score = len(words.intersection(loc_words))
        if score > best_score:
            best_score = score
            best_loc = loc
    return best_loc

def get_country_for_location(location: str) -> str:
    loc_lower = str(location).lower()
    if any(k in loc_lower for k in ["nouakchott", "akjoujt", "zouerate", "mauritania"]):
        return "Mauritania"
    elif any(k in loc_lower for k in ["block 5", "india"]):
        return "India"
    elif "guinea" in loc_lower:
        return "Guinea"
    elif "congo" in loc_lower:
        return "Congo"
    elif "sierra leone" in loc_lower:
        return "Sierra Leone"
    return "Nigeria"

def map_official_to_dropdown_office(loc: str) -> str:
    if not loc:
        return None
    loc_clean = loc.strip().lower()
    
    if loc_clean in ["lagos", "victoria island, lagos"]:
        return "Victoria Island, Lagos"
    if loc_clean in ["abuja", "abuja jabi office"]:
        return "Abuja Jabi Office"
    if loc_clean in ["agge base", "agge houseboat"]:
        return "Agge Houseboat"
    if loc_clean in ["agge vessels"]:
        return "Agge Vessels"
    if loc_clean in ["agu fs", "aggu flow-station"]:
        return "Aggu Flow-Station"
    if loc_clean in ["akamkpa", "akamkpa, calabar"]:
        return "Akamkpa, Calabar"
    if loc_clean in ["beneku fs", "beneku flow-station"]:
        return "Beneku Flow-Station"
    if loc_clean in ["base-phc-bogel", "bogel base"]:
        return "Bogel Base"
    if loc_clean in ["base-iko town", "iko town"]:
        return "Iko Town"
    if loc_clean in ["base-kwale", "lpg, kwale"]:
        return "LPG, Kwale"
    if loc_clean in ["elele mud plant", "mudplant elele, phc"]:
        return "MudPlant Elele, PHC"
    if loc_clean in ["omagwa", "omagwa base (ofs)"]:
        return "Omagwa Base (OFS)"
    if loc_clean in ["spfl ftz", "spfl, ikot abasi", "spfl vessels", "ikot abasi", "spfl"]:
        return "SPFL"
        
    for choice in [
        "Abuja Jabi Office", "Abuja Base Office", "Agge Houseboat", "Agge Vessels", "Aggu Flow-Station",
        "Akamkpa, Calabar", "Asemoku Jetty", "Beneku Flow-Station", "Bogel Base", "Eket",
        "Green, White House Eket", "Iko Town", "LPG, Kwale", "Lube Oil, Kwale", "Marine Vessels",
        "MudPlant Elele, PHC", "Ndoni Jetty", "Obudu", "Oguali Flow Station", "Omagwa Base (OFS)",
        "Port Harcourt Warehouse", "Seepco Base", "SPFL",
        "Three Century, Kwale", "Aerosphere, Lagos Airport", "Victoria Island, Lagos", "Warri Base",
        "Well Sites", "Wildlife, Calabar", "Enyi (Anambra)", "FHN Warri", "Gombe Base", "OML 26",
        "R.O Plant Sangotedo, Lagos", "Nouakchott", "Akjoujt", "Zouerate",
        "Block 5 - 73 East Avenue", "Congo", "Guinea", "Sierra Leone"
    ]:
        if choice.lower() == loc_clean:
            return choice
            
    return loc
