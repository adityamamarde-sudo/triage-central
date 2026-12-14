import os
import shutil
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Image as RLImage, Table, TableStyle, PageBreak, KeepTogether, HRFlowable
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch, cm
from reportlab.pdfgen import canvas

PDF_OUTPUT_PATH = "d:/HA_Urgency_Call_Classifier/SafeLine112_Visual_Report.pdf"
DOWNLOADS_PATH = "D:/Downloads/SafeLine112_Visual_Report.pdf"
IMAGES_DIR = "d:/HA_Urgency_Call_Classifier/images"

class NumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_decorations(num_pages)
            super().showPage()
        super().save()

    def draw_page_decorations(self, page_count):
        self.saveState()
        self.setFont("Helvetica", 8.5)
        self.setFillColor(colors.HexColor("#64748b"))
        
        # Draw header rule and text if past page 1
        page_w, page_h = A4
        margin = 36 # 0.5 inch

        # Footer
        footer_y = 26
        self.drawString(margin, footer_y, "SafeLine 112 - triage prototype (keyword-rule logic)")
        page_str = f"Page {self._pageNumber} of {page_count}"
        self.drawRightString(page_w - margin, footer_y, page_str)
        
        # Subtle footer line
        self.setStrokeColor(colors.HexColor("#e2e8f0"))
        self.setLineWidth(0.6)
        self.line(margin, footer_y + 12, page_w - margin, footer_y + 12)
        
        self.restoreState()

def build_pdf():
    margin = 36
    doc = SimpleDocTemplate(
        PDF_OUTPUT_PATH,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=36,
        bottomMargin=46
    )

    usable_w = A4[0] - 2 * margin # ~523 pt

    styles = getSampleStyleSheet()

    # Custom styles
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=24,
        leading=28,
        textColor=colors.HexColor('#0f172a'),
        spaceAfter=4
    )
    
    subtitle_style = ParagraphStyle(
        'DocSubtitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=11.5,
        leading=15,
        textColor=colors.HexColor('#334155'),
        spaceAfter=12
    )

    h1_style = ParagraphStyle(
        'Heading1_Custom',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=19,
        textColor=colors.HexColor('#0f172a'),
        spaceBefore=10,
        spaceAfter=6,
        keepWithNext=True
    )

    h2_style = ParagraphStyle(
        'Heading2_Custom',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=12,
        leading=16,
        textColor=colors.HexColor('#1e40af'),
        spaceBefore=8,
        spaceAfter=4,
        keepWithNext=True
    )

    body_style = ParagraphStyle(
        'Body_Custom',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=12.5,
        textColor=colors.HexColor('#1e293b'),
        spaceAfter=6
    )

    body_bold = ParagraphStyle(
        'Body_Bold',
        parent=body_style,
        fontName='Helvetica-Bold'
    )

    table_cell = ParagraphStyle(
        'TableCell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=8.5,
        leading=11.5,
        textColor=colors.HexColor('#1e293b')
    )

    table_header = ParagraphStyle(
        'TableHeader',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=8.5,
        leading=11.5,
        textColor=colors.HexColor('#ffffff')
    )

    principle_style = ParagraphStyle(
        'PrincipleStyle',
        parent=styles['Normal'],
        fontName='Helvetica-Oblique',
        fontSize=9.5,
        leading=13.5,
        textColor=colors.HexColor('#0f172a')
    )

    story = []

    # =========================================================
    # PAGE 1: TITLE, CONTROL ROOM HERO, OVERVIEW & ROOT CAUSE MAP
    # =========================================================
    story.append(Paragraph("SafeLine 112", title_style))
    story.append(Paragraph("Emergency call triage that ranks by urgency, never fails silently, and keeps a human in control", subtitle_style))

    # Control room hero image
    hero_path = os.path.join(IMAGES_DIR, "safeline_control_room.jpg")
    if os.path.exists(hero_path):
        img_hero = RLImage(hero_path, width=usable_w, height=usable_w * 0.38)
        story.append(img_hero)
        story.append(Spacer(1, 8))

    # Overview Table
    overview_data = [
        [Paragraph("<b>Problem</b>", body_style), Paragraph("Ineffective calls, slow response, weak call handling and mis-prioritised ambulances on 108/112.", body_style)],
        [Paragraph("<b>Approach</b>", body_style), Paragraph("A 7-layer pipeline: filter junk, score urgency, flag low confidence, call back dropped calls, and log every step.", body_style)],
        [Paragraph("<b>Languages</b>", body_style), Paragraph("Code-mixed Hindi, Marathi and English, with noise and panic speech.", body_style)],
        [Paragraph("<b>Status</b>", body_style), Paragraph("Working prototype using keyword rules to demonstrate the logic. A production version needs Indic speech recognition and a trained, calibrated model.", body_style)],
    ]
    t_overview = Table(overview_data, colWidths=[usable_w * 0.16, usable_w * 0.84])
    t_overview.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#f8fafc')),
        ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#e2e8f0')),
        ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('TOPPADDING', (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ('LEFTPADDING', (0,0), (-1,-1), 6),
        ('RIGHTPADDING', (0,0), (-1,-1), 6),
    ]))
    story.append(t_overview)
    story.append(Spacer(1, 6))

    # Design principle
    principle_p = Paragraph("<b>Design principle:</b> the system may rank, flag and recommend, but it must never lose a call. Every call ends in an explicit, logged state.", principle_style)
    story.append(principle_p)
    story.append(Spacer(1, 10))

    # Section 1: Root cause to fix map
    story.append(Paragraph("1. Root cause to fix map", h1_style))
    story.append(Paragraph("Each problem observed in 108/112 operations is tied to a specific cause and a specific layer that addresses it.", body_style))

    root_cause_data = [
        [
            Paragraph("Problem", table_header),
            Paragraph("Root cause", table_header),
            Paragraph("Fix in SafeLine 112", table_header),
            Paragraph("Layer", table_header)
        ],
        [
            Paragraph("Ineffective calls (silent, blank, prank, wrong number) occupy operators", table_cell),
            Paragraph("No pre-screening; every call is handled as a live emergency", table_cell),
            Paragraph("Detect silence, no-speech, repeat-prank patterns and wrong-number phrases; hold for quick review, never drop outright", table_cell),
            Paragraph("2", table_cell)
        ],
        [
            Paragraph("Slow response", table_cell),
            Paragraph("Calls handled in arrival order; urgency judged only after a long conversation", table_cell),
            Paragraph("Score urgency from the first seconds of speech and move critical calls to the top of the queue", table_cell),
            Paragraph("3, 4, 6", table_cell)
        ],
        [
            Paragraph("Weak call handling", table_cell),
            Paragraph("Noisy, panicked, code-mixed speech is misheard; dropped calls are not followed up", table_cell),
            Paragraph("Low-confidence flag sends unclear calls to a human; automatic call-back for dropped calls", table_cell),
            Paragraph("5, 7", table_cell)
        ],
        [
            Paragraph("Ambulance mis-prioritised", table_cell),
            Paragraph("Dispatch order based on arrival time or operator impression", table_cell),
            Paragraph("Ranked queue with urgency score and visible reason codes so the dispatcher sees why a call is ranked", table_cell),
            Paragraph("4, 6", table_cell)
        ],
        [
            Paragraph("Failures go unnoticed", table_cell),
            Paragraph("No audit trail of what happened to each call", table_cell),
            Paragraph("Every call carries a state and a log; nothing can be left undefined", table_cell),
            Paragraph("7", table_cell)
        ]
    ]

    t_root_cause = Table(root_cause_data, colWidths=[usable_w * 0.22, usable_w * 0.26, usable_w * 0.44, usable_w * 0.08])
    t_root_cause.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0f172a')),
        ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.HexColor('#ffffff'), colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ('LEFTPADDING', (0,0), (-1,-1), 5),
        ('RIGHTPADDING', (0,0), (-1,-1), 5),
    ]))
    story.append(t_root_cause)

    story.append(PageBreak())

    # =========================================================
    # PAGE 2: 7-LAYER ARCHITECTURE & OPERATIONAL DISPATCH DASHBOARD
    # =========================================================
    story.append(Paragraph("2. The 7-layer architecture", h1_style))
    story.append(Paragraph("A call passes through the layers in order. Layers 2 to 5 only ever add information or raise a flag; they do not close a call.", body_style))

    arch_table_data = [
        [
            Paragraph("#", table_header),
            Paragraph("Layer", table_header),
            Paragraph("What it does", table_header),
            Paragraph("Prototype", table_header),
            Paragraph("Real version", table_header)
        ],
        [
            Paragraph("1", table_cell),
            Paragraph("Intake", table_cell),
            Paragraph("Receives the call, captures audio and metadata (time, number, location if available)", table_cell),
            Paragraph("Simulated call record", table_cell),
            Paragraph("Telephony / CAD integration", table_cell)
        ],
        [
            Paragraph("2", table_cell),
            Paragraph("Junk filter", table_cell),
            Paragraph("Flags silent, blank, prank and wrong-number calls using silence length, no-speech and phrase checks", table_cell),
            Paragraph("Rules on text and silence flag", table_cell),
            Paragraph("Voice activity detection, repeat-caller history", table_cell)
        ],
        [
            Paragraph("3", table_cell),
            Paragraph("Speech to text", table_cell),
            Paragraph("Converts speech to text in Hindi, Marathi, English and mixes of them", table_cell),
            Paragraph("Typed or pasted transcript", table_cell),
            Paragraph("Indic ASR tuned for noise and panic speech", table_cell)
        ],
        [
            Paragraph("4", table_cell),
            Paragraph("Urgency score", table_cell),
            Paragraph("Matches keywords and phrases (e.g. breathing, unconscious, accident, bleeding, fire) to a 1 to 5 score with reason codes", table_cell),
            Paragraph("Keyword rules", table_cell),
            Paragraph("Trained, calibrated model, rules kept as a safety floor", table_cell)
        ],
        [
            Paragraph("5", table_cell),
            Paragraph("Confidence check", table_cell),
            Paragraph("If the transcript is short, garbled or ambiguous, the call is flagged NEEDS HUMAN REVIEW instead of guessed", table_cell),
            Paragraph("Length and match-count threshold", table_cell),
            Paragraph("Calibrated confidence from the model", table_cell)
        ],
        [
            Paragraph("6", table_cell),
            Paragraph("Priority queue", table_cell),
            Paragraph("Ranks live calls by score and waiting time and shows reason codes to the dispatcher", table_cell),
            Paragraph("Sorted list", table_cell),
            Paragraph("Integration with ambulance allocation", table_cell)
        ],
        [
            Paragraph("7", table_cell),
            Paragraph("Call-back & audit", table_cell),
            Paragraph("Auto call-back for dropped calls; logs every state change so no call fails silently", table_cell),
            Paragraph("Simulated call-back queue and log", table_cell),
            Paragraph("Telephony call-back and tamper-proof logs", table_cell)
        ]
    ]

    t_arch = Table(arch_table_data, colWidths=[usable_w * 0.05, usable_w * 0.17, usable_w * 0.38, usable_w * 0.18, usable_w * 0.22])
    t_arch.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0f172a')),
        ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.HexColor('#ffffff'), colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0,0), (-1,-1), 3),
        ('BOTTOMPADDING', (0,0), (-1,-1), 3),
        ('LEFTPADDING', (0,0), (-1,-1), 4),
        ('RIGHTPADDING', (0,0), (-1,-1), 4),
    ]))
    story.append(t_arch)
    story.append(Spacer(1, 6))

    story.append(Paragraph("<b>Flow:</b> Intake, Junk filter, Speech to text, Urgency score, Confidence check, Priority queue, Call-back and audit. A flagged call stays in the queue and is highlighted; it is never hidden.", body_style))
    story.append(Spacer(1, 4))

    # Architecture Overview Diagram
    arch_diagram_path = os.path.join(IMAGES_DIR, "feature_overview_architecture.png")
    if os.path.exists(arch_diagram_path):
        story.append(RLImage(arch_diagram_path, width=usable_w, height=usable_w * 0.44))
        story.append(Spacer(1, 4))

    # Dispatcher UI Mockup
    ui_mock_path = os.path.join(IMAGES_DIR, "dispatcher_dashboard_ui.jpg")
    if os.path.exists(ui_mock_path):
        story.append(RLImage(ui_mock_path, width=usable_w, height=usable_w * 0.44))

    story.append(PageBreak())

    # =========================================================
    # PAGE 3: FEATURE 1 (INTAKE) & FEATURE 2 (JUNK FILTER)
    # =========================================================
    story.append(Paragraph("Detailed Feature Walkthrough (Layers 1 & 2)", h1_style))
    
    # Feature 1
    story.append(Paragraph("Layer 1: Emergency Call Intake & Telemetry", h2_style))
    story.append(Paragraph("Receives the incoming 112/108 call, establishes the telephony channel, and captures critical telemetry including timestamp, caller phone number, GPS cell tower coordinates, and the dual-channel audio stream. Generates a unique incident tracking record.", body_style))
    
    f1_img = os.path.join(IMAGES_DIR, "feature1_call_intake.png")
    if os.path.exists(f1_img):
        story.append(RLImage(f1_img, width=usable_w, height=usable_w * 0.44))
        story.append(Spacer(1, 10))

    # Feature 2
    story.append(Paragraph("Layer 2: Smart Junk & Silence Filter", h2_style))
    story.append(Paragraph("Pre-screens frivolous, silent, prank, and wrong-number calls that overwhelm emergency call centers. Utilizes Voice Activity Detection (VAD) and repeat-prank caller history. <b>Crucial safety rule:</b> junk calls are placed on a rapid human verification hold, never deleted or dropped outright, guarding against silent domestic violence or choking emergencies.", body_style))
    
    f2_img = os.path.join(IMAGES_DIR, "feature2_junk_filter.png")
    if os.path.exists(f2_img):
        story.append(RLImage(f2_img, width=usable_w, height=usable_w * 0.44))

    story.append(PageBreak())

    # =========================================================
    # PAGE 4: FEATURE 3 (INDIC ASR) & FEATURE 4 (URGENCY SCORER)
    # =========================================================
    story.append(Paragraph("Detailed Feature Walkthrough (Layers 3 & 4)", h1_style))

    # Feature 3
    story.append(Paragraph("Layer 3: Multilingual Indic Speech-to-Text", h2_style))
    story.append(Paragraph("Transcribes real-world emergency calls across code-mixed Hindi, Marathi, English, and local dialects. Employs acoustic noise suppression and panic speech normalizers to extract keywords accurately even amidst sirens, traffic, sobbing, and screams.", body_style))
    
    f3_img = os.path.join(IMAGES_DIR, "feature3_speech_to_text.png")
    if os.path.exists(f3_img):
        story.append(RLImage(f3_img, width=usable_w, height=usable_w * 0.44))
        story.append(Spacer(1, 10))

    # Feature 4
    story.append(Paragraph("Layer 4: Explainable Urgency Scoring Engine", h2_style))
    story.append(Paragraph("Translates transcript tokens and caller distress signals into an explainable 1 to 5 urgency scale with visible reason codes. A critical keyword safety floor guarantees that life-threatening symptoms (breathing arrest, severe bleeding, unconsciousness) automatically enforce a Level 4 or 5 floor regardless of ML uncertainty.", body_style))

    f4_img = os.path.join(IMAGES_DIR, "feature4_urgency_scorer.png")
    if os.path.exists(f4_img):
        story.append(RLImage(f4_img, width=usable_w, height=usable_w * 0.44))

    story.append(PageBreak())

    # =========================================================
    # PAGE 5: FEATURE 5 (CONFIDENCE) & FEATURE 6 (PRIORITY QUEUE)
    # =========================================================
    story.append(Paragraph("Detailed Feature Walkthrough (Layers 5 & 6)", h1_style))

    # Feature 5
    story.append(Paragraph("Layer 5: Confidence Check & Human Fallback", h2_style))
    story.append(Paragraph("Implements the fundamental principle: <b>'Doubt goes UP, not down.'</b> When transcripts are short (<3 words), garbled by noise, or ambiguous, SafeLine 112 refuses to guess a low priority. Instead, it flags the call with <code>NEEDS HUMAN REVIEW</code> and promotes it for senior operator intervention.", body_style))

    f5_img = os.path.join(IMAGES_DIR, "feature5_confidence_check.png")
    if os.path.exists(f5_img):
        story.append(RLImage(f5_img, width=usable_w, height=usable_w * 0.44))
        story.append(Spacer(1, 10))

    # Feature 6
    story.append(Paragraph("Layer 6: Dynamic Dispatch Priority Queue", h2_style))
    story.append(Paragraph("Replaces traditional First-In First-Out (FIFO) queueing with a live dynamic triage priority formula: <code>Priority = Urgency × (1 + α × Wait_Time)</code>. Critical emergencies jump straight to the top of the dispatcher board with clear reason codes for rapid ambulance assignment.", body_style))

    f6_img = os.path.join(IMAGES_DIR, "feature6_priority_queue.png")
    if os.path.exists(f6_img):
        story.append(RLImage(f6_img, width=usable_w, height=usable_w * 0.44))

    story.append(PageBreak())

    # =========================================================
    # PAGE 6: FEATURE 7 (CALL-BACK & AUDIT) & AMBULANCE CAD INTEGRATION
    # =========================================================
    story.append(Paragraph("Detailed Feature Walkthrough (Layer 7 & Field CAD)", h1_style))

    # Feature 7
    story.append(Paragraph("Layer 7: Auto Call-Back & Zero-Silent-Failure Audit Trail", h2_style))
    story.append(Paragraph("Guarantees that no caller in distress is abandoned. If an urgent call disconnects prematurely, an automated telephony dialer immediately triggers an outbound call-back loop. Every single call transitions through an explicit, tamper-proof state machine.", body_style))

    f7_img = os.path.join(IMAGES_DIR, "feature7_callback_audit.png")
    if os.path.exists(f7_img):
        story.append(RLImage(f7_img, width=usable_w, height=usable_w * 0.44))
        story.append(Spacer(1, 10))

    # Ambulance CAD Integration Visual
    story.append(Paragraph("Field Dispatch: Ambulance Computer-Aided Dispatch (CAD) Integration", h2_style))
    story.append(Paragraph("Real-time telemetry and triage data feed directly into the responding ambulance's onboard tablet, showing verified reason codes, caller GPS, and hospital ER alerts before arrival.", body_style))

    cad_img = os.path.join(IMAGES_DIR, "ambulance_dispatch_cad.jpg")
    if os.path.exists(cad_img):
        story.append(RLImage(cad_img, width=usable_w, height=usable_w * 0.44))

    story.append(PageBreak())

    # =========================================================
    # PAGE 7: SAFETY RULES, PROTOTYPE VS REAL, & EVALUATION
    # =========================================================
    story.append(Paragraph("3. Safety rules", h1_style))
    story.append(Paragraph("The following rules are part of the design, not optional settings.", body_style))

    safety_rules_text = (
        "• <b>No silent failures.</b> Every call ends in one explicit state: Dispatched, Closed by a named operator, Call-back pending, or Needs human review. A call with no state is treated as a system fault and raises an alert.<br/>"
        "• <b>Humans lower or close; the system does not.</b> Only a named operator can lower the urgency of a call or close it, and the reason is recorded. The system itself can raise urgency or flag a call, but cannot downgrade or close one on its own.<br/>"
        "• <b>Doubt goes up, not down.</b> When confidence is low, the call is escalated for review rather than defaulted to low priority.<br/>"
        "• <b>Junk is held, not deleted.</b> A call flagged as prank or wrong number is kept visible for a quick human check before it is closed, because a real emergency can look like noise.<br/>"
        "• <b>Explainable.</b> Each score shows the matched words or conditions that produced it, so a dispatcher can verify it in seconds.<br/>"
        "• <b>Dropped calls are followed up.</b> A call that ends abruptly with any urgent signal triggers an automatic call-back, and repeated failure is escalated to an operator."
    )
    story.append(Paragraph(safety_rules_text, body_style))
    story.append(Spacer(1, 4))

    # Safety Rules Infographic
    safety_img = os.path.join(IMAGES_DIR, "safety_rules_framework.png")
    if os.path.exists(safety_img):
        story.append(RLImage(safety_img, width=usable_w, height=usable_w * 0.38))
        story.append(Spacer(1, 6))

    story.append(Paragraph("4. Prototype vs real system", h1_style))
    story.append(Paragraph(
        "SafeLine 112 as built is a working triage prototype that uses transparent keyword rules to demonstrate the logic and the user flow. It does not claim to understand speech. A real deployment would require:<br/>"
        "• Indic speech recognition that handles Hindi, Marathi, English and code-mixing under noise and panic.<br/>"
        "• A trained and calibrated model, evaluated on real, consented, anonymised call data, with measured under-triage rates.<br/>"
        "• Rules retained as a safety floor, so that critical keywords always raise a flag regardless of the model.<br/>"
        "• Integration with telephony, CAD and ambulance tracking, plus privacy and legal review for call recordings.<br/>"
        "• Pilot with dispatchers, with their feedback used to tune thresholds before wider use.",
        body_style
    ))
    story.append(Spacer(1, 6))

    story.append(Paragraph("5. Planned evaluation", h1_style))
    eval_data = [
        [Paragraph("Metric", table_header), Paragraph("Why it matters", table_header)],
        [Paragraph("Under-triage rate (critical calls ranked low)", table_cell), Paragraph("The most dangerous error; target is as close to zero as possible", table_cell)],
        [Paragraph("Time from call start to correct priority", table_cell), Paragraph("Measures the response-time benefit", table_cell)],
        [Paragraph("Share of calls flagged for review", table_cell), Paragraph("Shows whether the human workload stays manageable", table_cell)],
        [Paragraph("Dropped calls called back within target time", table_cell), Paragraph("Tests call handling", table_cell)],
        [Paragraph("Calls with no final state", table_cell), Paragraph("Must be zero (no silent failures)", table_cell)],
    ]
    t_eval = Table(eval_data, colWidths=[usable_w * 0.42, usable_w * 0.58])
    t_eval.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#0f172a')),
        ('BOX', (0,0), (-1,-1), 1, colors.HexColor('#cbd5e1')),
        ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#e2e8f0')),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.HexColor('#ffffff'), colors.HexColor('#f8fafc')]),
        ('TOPPADDING', (0,0), (-1,-1), 3),
        ('BOTTOMPADDING', (0,0), (-1,-1), 3),
        ('LEFTPADDING', (0,0), (-1,-1), 5),
        ('RIGHTPADDING', (0,0), (-1,-1), 5),
    ]))
    story.append(t_eval)

    # Build the document
    doc.build(story, canvasmaker=NumberedCanvas)
    print(f"Generated PDF successfully at {PDF_OUTPUT_PATH}")

    # Copy to downloads
    try:
        shutil.copyfile(PDF_OUTPUT_PATH, DOWNLOADS_PATH)
        print(f"Copied to downloads: {DOWNLOADS_PATH}")
    except Exception as e:
        print(f"Could not copy to downloads: {e}")

if __name__ == '__main__':
    build_pdf()
