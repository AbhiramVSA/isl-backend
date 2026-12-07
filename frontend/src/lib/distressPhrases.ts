/** The phrases the recognition service listens for, by the English keyword it reports.
    Copied from DISTRESS_KEYWORDS in isl-recognition-safety/backend/app/api/audio.py and used only to mark
    words in a transcript: if this list falls behind, the keyword chips are still right. */
export const distressPhrases: Record<string, string[]> = {
  "help": ["help", "madad", "madat", "maddad", "sahayata", "sahayam", "saayam", "मदद", "सहायता", "సహాయం", "సహాయము", "సాయం", "సహాయపడండి", "सहायं"],
  "save me": ["save me", "save us", "rescue me", "rescue us", "bachao", "bachaao", "bachaiye", "bacha lo", "kapadandi", "kaapadandi", "kapadu", "kaapadu", "rakshinchandi", "rakshinchu", "बचाओ", "बचाइए", "बचाइये", "बचा लो", "కాపాడండి", "కాపాడు", "కాపాడండీ", "రక్షించండి", "రక్షించు", "कापाडंडी", "कापादंदी"],
  "police": ["police", "pulis", "polisulu", "पुलिस", "पोलिस", "పోలీస్", "పోలీసు", "పోలీసులు", "పోలీసులను", "పోలీసులకు"],
  "ambulance": ["ambulance", "ambulence", "एंबुलेंस", "एम्बुलेंस", "ऐम्बुलेंस", "అంబులెన్స్", "అంబులెన్సు", "అంబులెన్స్ను"],
  "emergency": ["emergency", "aapatkal", "apatkal", "atyavasaram", "इमरजेंसी", "इमर्जेंसी", "आपातकाल", "आपातकालीन", "అత్యవసరం", "అత్యవసర", "ఎమర్జెన్సీ"],
  "fire": ["fire", "aag", "nippu", "mantalu", "agni pramadam", "आग", "నిప్పు", "మంటలు", "అగ్ని ప్రమాదం", "అగ్నిప్రమాదం"],
  "bleeding": ["bleeding", "blood", "khoon", "khun", "raktham", "raktam", "raktasravam", "खून", "రక్తం", "రక్తస్రావం"],
  "hurt": ["hurt", "hurts", "hurting", "injured", "injury", "wounded", "chot", "zakhmi", "ghayal", "dard ho raha", "gayam", "gaayam", "debba tagilindi", "debbalu", "noppi", "चोट", "जख्मी", "घायल", "दर्द", "గాయం", "గాయాలు", "గాయమైంది", "దెబ్బ", "దెబ్బలు", "నొప్పి"],
  "attack": ["attack", "attacked", "attacking", "attacker", "hitting me", "beating me", "hamla", "humla", "maar rahe", "maar raha", "mat maro", "daadi chestunnaru", "dadi chestunnaru", "dadi chesaru", "kodutunnaru", "kottakandi", "हमला", "मार रहे", "मार रहा", "मत मारो", "దాడి", "కొడుతున్నారు", "కొడుతున్నాడు", "కొట్టకండి"],
  "kill": ["kill me", "kill us", "killing me", "going to kill", "murder", "maar dalega", "maar dalenge", "maar dega", "jaan se maar", "champestadu", "champestaru", "champutaru", "मार डालेगा", "मार डालेंगे", "मार देगा", "जान से मार", "हत्या", "చంపేస్తాడు", "చంపేస్తారు", "చంపుతారు", "హత్య"],
  "kidnapping": ["kidnap", "kidnapped", "kidnapping", "kidnapper", "kidnappers", "abducted", "abduction", "apaharan", "agwa", "apaharana", "अपहरण", "अगवा", "किडनैप", "అపహరణ", "కిడ్నాప్"],
  "rape": ["rape", "raped", "raping", "balatkar", "atyacharam", "बलात्कार", "रेप", "అత్యాచారం", "మానభంగం"],
  "weapon": ["weapon", "weapons", "hathiyar", "hathiyaar", "ayudham", "aayudham", "हथियार", "ఆయుధం", "ఆయుధాలు"],
  "knife": ["knife", "knives", "stabbed", "stabbing", "chaku", "chaaku", "chakku", "katti", "kathi", "चाकू", "చాకు", "కత్తి", "కత్తితో"],
  "gun": ["gun", "guns", "pistol", "gunshot", "shooting", "bandook", "banduk", "goli maar", "goli chali", "goli lagi", "tupaki", "thupaki", "बंदूक", "बन्दूक", "पिस्तौल", "गोली मार", "गोली चली", "गोली लगी", "తుపాకీ", "తుపాకి", "తుపాకీతో"],
  "stop": ["stop", "ruko", "roko", "aapandi", "रुको", "रोको", "रुक जाओ", "ఆపండి", "ఆపు", "ఆగండి"],
  "let me go": ["let me go", "let go of me", "leave me alone", "dont touch me", "chhodo mujhe", "chodo mujhe", "mujhe chhodo", "mujhe chodo", "chhod do", "chod do", "vadileyandi", "vadilipettandi", "nannu vadulu", "nannu vadileyi", "मुझे छोड़ो", "छोड़ो मुझे", "छोड़ दो", "వదిలేయండి", "వదిలిపెట్టండి", "నన్ను వదులు", "నన్ను వదిలేయ్"],
  "danger": ["danger", "dangerous", "khatra", "khatre", "pramadam", "pramadamlo", "खतरा", "खतरे", "ప్రమాదం", "ప్రమాదంలో"],
  "accident": ["accident", "crash", "durghatna", "एक्सीडेंट", "ऐक्सिडेंट", "दुर्घटना", "యాక్సిడెంట్", "రోడ్డు ప్రమాదం"],
  "trapped": ["trapped", "stuck inside", "locked in", "locked inside", "phas gaya", "phas gayi", "phas gaye", "fas gaya", "fas gayi", "phansa", "chikkukunnanu", "chikkukunnam", "irukkupoyanu", "फंस गया", "फंस गई", "फंस गयी", "फंस गए", "फस गया", "फस गई", "చిక్కుకున్నాను", "చిక్కుకున్నాం", "చిక్కుకుపోయాను", "ఇరుక్కుపోయాను"],
  "can't breathe": ["cant breathe", "cannot breathe", "can not breathe", "saans nahi", "sans nahi", "oopiri aadatam ledu", "oopiri adatledu", "सांस नहीं", "ఊపిరి ఆడటం లేదు", "ఊపిరి ఆడట్లేదు"]
};
