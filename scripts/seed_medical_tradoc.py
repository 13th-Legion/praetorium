#!/usr/bin/env python3
"""Split the umbrella "Medical" TRADOC item (Block 1) into six markdown subjects.

Source: "Tactical Medical Quick-Reference Skill Checklists" (SSG Moreno, S5).
Content maps to six distinct subjects so each renders as its own document in
the training library instead of one bundled item. Idempotent: archives the old
"Medical" subject and upserts the six replacements by (block, name).
"""

import os
import re
import sys

import psycopg2

DB_URL = os.environ.get("DATABASE_URL_SYNC")
if not DB_URL:
    print("ERROR: DATABASE_URL_SYNC environment variable is not set.", file=sys.stderr)
    sys.exit(1)
m = re.match(r'postgresql\+psycopg2://([^:]+):([^@]+)@([^:]+):(\d+)/(.+)', DB_URL)
if not m:
    print("ERROR: could not parse DATABASE_URL_SYNC", file=sys.stderr)
    sys.exit(1)
DB_PARAMS = {
    "user": m.group(1), "password": m.group(2),
    "host": m.group(3), "port": int(m.group(4)), "dbname": m.group(5),
}

BLOCK = 1
BLOCK_NAME = "Theory & Medical"

# (name, sort_order, doc_body)  — Cav's ordering.
SUBJECTS = [
    ("Automated External Defibrillator", 4, """**Goal:** Rapidly analyze heart rhythm and safely deliver defibrillation without delaying compressions.

1. **Power On** — Turn on the AED immediately upon arrival and follow its voice/visual prompts.
2. **Prep the Chest** — Expose the bare chest; rapidly wipe away sweat/water, and shave or remove heavy chest hair if the pads won't adhere.
3. **Pad Placement** — Peel and press the pads firmly onto bare skin:
   - **Upper right:** below the right collarbone, to the right of the sternum.
   - **Lower left:** below and to the left of the left nipple (mid-axillary line).
   - Avoid placing pads directly over implanted pacemakers/defibrillators or medication patches.
4. **Clear & Analyze** — Loudly state "Clear!", visually confirm no one is touching the casualty, and allow the AED to analyze.
5. **Deliver Shock (if advised):**
   - Loudly announce "Everybody clear — shocking!" and sweep visually from head to toe.
   - Press the flashing SHOCK button (or allow a fully automatic unit to discharge).
6. **Immediate Resume** — Immediately resume chest compressions for 2 minutes (5 cycles of 30:2) before the next rhythm analysis. Leave pads attached until higher-level care takes over."""),
    ("Cardiopulmonary Resuscitation", 5, """**Goal:** Maintain cerebral and coronary perfusion immediately upon recognizing cardiac arrest.

1. **Verify Arrest** — Check responsiveness (tap and shout), and simultaneously check breathing and carotid pulse for no more than 10 seconds.
2. **Activate & Call** — Direct a specific teammate to call 911/MEDEVAC and retrieve the AED.
3. **Positioning** — Place the casualty supine on a firm, flat surface; expose the bare chest.
4. **Hand Placement** — Place the heel of one hand on the center of the chest (lower half of the sternum), place the second hand on top, and interlock the fingers.
5. **Compressions:**
   - **Rate:** 100–120 per minute.
   - **Depth:** 2 to 2.4 inches (5–6 cm).
   - **Recoil:** Allow complete chest recoil between compressions without leaning on the chest.
   - **Minimize pauses:** keep any interruption under 10 seconds (compression fraction greater than 80%).
6. **Breaths (if equipped & trained)** — Deliver 30 compressions : 2 breaths (1 second per breath, just enough for visible chest rise) using a pocket mask or BVM; otherwise perform continuous hands-only compressions until the AED arrives."""),
    ("Nasopharyngeal Airway Insertion", 6, """**Goal:** Establish and maintain a patent airway in an unconscious casualty with an intact gag reflex.

1. **Contraindication Check** — Inspect for clear fluid/blood draining from the ears or nose, or severe mid-face trauma. Do NOT insert if a basilar skull fracture is suspected.
2. **Sizing** — Measure from the tip of the casualty's nostril to the earlobe (or angle of the jaw).
3. **Lubrication** — Coat the distal tube generously with water-soluble lubricant (or the casualty's saliva in austere field conditions).
4. **Insertion:**
   - Gently push the tip of the nose upward to expose the right nostril.
   - Insert the tube with the bevel facing the nasal septum (toward the center).
   - Advance straight back along the floor of the nasal cavity (perpendicular to the face, not upward toward the eyes) until the flange rests flush against the nostril.
   - If resistance occurs, rotate slightly or switch to the left nostril (rotate 180° once past the nasal cavity so the curve follows the pharynx).
5. **Verify** — Reassess chest rise and air movement."""),
    ("Recovery Position", 7, """**Goal:** Protect the airway from aspiration in an unconscious, breathing casualty with no suspected spinal injury.

1. **Pre-Check** — Confirm the casualty is breathing adequately and has no suspected neck/spine trauma or unstabilized pelvic/femur fractures.
2. **Arm Setup** — Kneel beside the casualty; place the arm nearest you at a 90° angle to the body, palm facing up.
3. **Opposite Arm** — Bring the far arm across the chest and hold the back of that hand against the cheek nearest you.
4. **Leg Setup** — With your other hand, grasp the far knee and pull it up until the foot is flat on the ground.
5. **Roll** — Keeping the casualty's hand pressed to their cheek, pull the raised knee toward you to roll them smoothly onto their side as a single unit.
6. **Stabilize & Monitor** — Adjust the top leg so both hip and knee are bent at 90°; tilt the head back slightly to keep the airway open and drain fluids; continuously monitor breathing."""),
    ("S.M.A.R.C.H.E.", 8, """**Goal:** A structured primary assessment and care-prioritization mnemonic for tactical/field emergency medicine — treat life-threatening conditions in order of immediate lethality.

- **S — Security / Scene Safety:** Confirm threats are suppressed, the environment is safe, and appropriate PPE (such as gloves) is worn before rendering aid.
- **M — Massive Hemorrhage:** Identify and control life-threatening external bleeding first — direct pressure, wound packing with hemostatic/plain gauze, or tourniquets.
- **A — Airway:** Open and maintain a patent airway (head-tilt/chin-lift, jaw thrust, recovery position, or adjuncts such as an NPA/OPA when indicated).
- **R — Respirations / Breathing:** Assess breathing adequacy, expose and inspect the chest, manage open/tension chest wounds as trained, and support ventilation/oxygenation.
- **C — Circulation:** Assess perfusion/pulse, control any remaining bleeding, perform high-quality chest compressions for cardiac arrest, and apply/operate an AED when indicated.
- **H — Hypothermia / Head Injury:** Prevent heat loss (insulate off the ground, cover, keep dry) and screen for/manage head, facial, or spinal trauma.
- **E — Everything Else / Evacuation:** Address secondary injuries (fractures/splinting, burns, pain, reassessment) and coordinate casualty packaging, handoff, and evacuation/MEDEVAC."""),
    ("Stop the Bleed", 9, """**Goal:** Stop life-threatening extremity or junctional bleeding before airway/breathing interventions.

1. **Scene & PPE** — Confirm the threat is suppressed and the scene is safe; don gloves.
2. **Expose & Identify** — Cut or rip clothing away to locate the exact source of bright red, pulsing, or pooling blood.

**Extremity Bleed — Tourniquet (TQ):**
- **Placement:** 2–3 inches above the wound (never over a joint), or high and tight on the limb if the exact site is unclear.
- **Tighten:** Pull the strap completely taut so fewer than 3 fingers fit underneath; secure the Velcro.
- **Windlass:** Twist the windlass rod until bright red bleeding stops and the distal pulse is absent; lock the rod in the clip and secure the strap over the rod.
- **Second TQ:** If bleeding persists after tightening, apply a second TQ immediately above the first.
- **Document:** Mark the exact time of application on the TQ strap or the casualty's forehead.

**Junctional Bleed (Groin / Axilla / Neck) — Wound Packing:**
- **Pack:** Wipe away pooled blood; pack hemostatic or plain gauze tightly directly onto the bleeding vessel while maintaining constant downward pressure.
- **Hold:** Maintain firm, uninterrupted direct pressure for 3 minutes (hemostatic) or 10 minutes (standard gauze).
- **Wrap:** Secure with an emergency pressure bandage without releasing pressure."""),
]


def main():
    conn = psycopg2.connect(**DB_PARAMS)
    cur = conn.cursor()

    # Archive the old umbrella subject (soft-delete, keeps any signoffs).
    cur.execute(
        "UPDATE tradoc_items SET archived = TRUE WHERE block = %s AND name = %s AND archived = FALSE",
        (BLOCK, "Medical"),
    )
    if cur.rowcount:
        print(f"  archived umbrella 'Medical'")

    for name, sort_order, body in SUBJECTS:
        cur.execute(
            "SELECT id FROM tradoc_items WHERE block = %s AND name = %s",
            (BLOCK, name),
        )
        row = cur.fetchone()
        if row:
            cur.execute(
                "UPDATE tradoc_items SET doc_type = 'markdown', doc_title = %s, "
                "doc_body = %s, sort_order = %s, archived = FALSE WHERE id = %s",
                (name, body, sort_order, row[0]),
            )
            print(f"  updated: {name}")
        else:
            cur.execute(
                "INSERT INTO tradoc_items (block, block_name, name, sort_order, "
                "optional, archived, doc_type, doc_title, doc_body) "
                "VALUES (%s, %s, %s, %s, FALSE, FALSE, 'markdown', %s, %s)",
                (BLOCK, BLOCK_NAME, name, sort_order, name, body),
            )
            print(f"  inserted: {name}")

    conn.commit()
    cur.close()
    conn.close()
    print("\n✅ Medical subjects seeded.")


if __name__ == "__main__":
    main()
