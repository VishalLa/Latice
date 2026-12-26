import importlib
from pathlib import Path
from typing import List, Tuple, Dict, Any, Optional

COLUMN_GAP_RATIO = 1.0
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

class Block:
    """
    One detected word returned by PaddleOCR.

    Attributes
    ----------
    x, y : top-left pixel coordinates of the bounding box
    text : recognised text
    conf : recognition confidence in [0, 1]
    w, h : width and height of the bounding box (extra fields; the line rebuilder
           needs them to group boxes into lines and to measure column gaps)
    """

    def __init__(
        self, x: int, y: int, text: str, conf: float, w: float = 0, h: float = 0
    ) -> None:
        self.x    = x
        self.y    = y
        self.text = text
        self.conf = conf
        self.w    = w
        self.h    = h
    
    @property
    def x1(self) -> float:
        """Right edge of the box"""
        return self.x + self.w
    
    @property
    def yc(self) -> float:
        """Vertical centre of the box."""
        return self.y + self.h / 2.0

    def __repr__(self) -> str:
        return f"Block(y={self.y}, x={self.x}, text={self.text!r})"


class OCR: 
    """
    initlize paddleOCR and detect char
    """
    def __init__(
        self, lang: str = "en", use_gpu: bool = False
    ) -> None:
        try:
            importlib.import_module("pyclipper")
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise RuntimeError(
                "PaddleOCR is required for scanned-page extraction. "
                "Install entry_point/requirements.txt."
            ) from exc

        try:    # PaddleOCR 3.x
            self.ocr = PaddleOCR(
                lang=lang,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_textline_orientation=True,
                use_gpu=use_gpu
            ) 
        except Exception:   # PaddleOCR 2.x
            self.ocr = PaddleOCR(
                use_angle_cls=True, 
                lang=lang,
                show_log=False, 
                use_gpu=use_gpu
            )       
            
    @staticmethod
    def _poly_to_bbox(poly) -> Tuple[float, float, float, float]:
        xs = [float(p[0]) for p in poly]
        ys = [float(p[1]) for p in poly]
        return min(xs), min(ys), max(xs), max(ys)


    def ocr_to_blocks(
        self, ocr_result: dict
    ) -> List[Block]:
        """
        Normalise PaddleOCR 3.x (dict-like) and 2.x (nested list) output to Block list
        """
        blocks: List[Block] = []
        if not ocr_result or not ocr_result[0]:
            return blocks
        
        for page in ocr_result or []:
            if page is None:
                continue
            
            if hasattr(page, "keys") and "rec_texts" in page: # 3.x
                texts = list(page["rec_texts"])
                scores = list(page["rec_scores"]) if "rec_scores" in page else [1.0] * len(texts)
                polys = page["rec_polys"] if "rec_polys" in page else page["dt_polys"]
                
                for text, score, poly in zip(texts, scores, polys):
                    x0, y0, x1, y1 = self._poly_to_bbox(poly=poly)
                    blocks.append(Block(
                        x=x0, y=y0, text=str(text), conf=float(score), w=x1-x0, h=y1-y0
                    ))
            else:    # 2.x: [[poly, (text, score)], ...]
                for item in page:
                    poly, (text, score) = item[0], item[1]
                    x0, y0, x1, y1 = self._poly_to_bbox(poly=poly)
                    blocks.append(Block(
                        x=x0, y=y0, text=str(text), conf=float(score), w=x1-x0, h=y1-y0
                    ))
        
        return blocks


    def ocr_image(
        self, image_path: Path
    ) -> List[Block]:
        if hasattr(self.ocr, "predict"):
            result = self.ocr.predict(str(image_path))
        else:
            result = self.ocr.ocr(str(image_path), cls=True)
            
        return self.ocr_to_blocks(
            list(result) if result is not None else []
        )
        
    
    @staticmethod
    def blocks_to_text(
        blocks: List[Block]
    ) -> str:
        """
        Rebuild reading-order text from boxes.

        Boxes whose vertical centres are close are placed on one line (left -> right).
        A horizontal gap wider than `column_gap_ratio` x (median text height) is written
        as " | " so table columns stay separable for the parser.
        """
        blocks = [b for b in blocks if b.text and b.text.strip()]
        if not blocks:
            return ""
        
        heights = sorted(max(b.h, 1e-6) for b in blocks)
        med_h = heights[len(heights) // 2]
        blocks.sort(key=lambda b: (b.yc, b.x))
        
        lines: List[Dict[str, Any]] = []
        for b in blocks:
            if lines:
                ln = lines[-1]
                if abs(b.yc - ln["yc"]) <= 0.55 * min(max(b.h, 1e-6), ln["h"]):
                    ln["blocks"].append(b)
                    n = len(ln["blocks"])
                    ln["yc"] += (b.yc - ln["yc"]) / n
                    ln["h"] = max(ln["h"], b.h) if n == 2 else ln["h"]
                    continue
            lines.append({
                "yc": b.yc, 
                "h": max(b.h, 1e-6), 
                "blocks": [b]
            })
            
        out: List[str] = []
        for ln in lines:
            parts: List[str] = []
            prev: Optional[Block] = None
            for b in sorted(ln["blocks"], key=lambda t: t.x):
                if prev is not None:
                    gap = b.x - prev.x1
                    parts.append(
                        " | " if gap > COLUMN_GAP_RATIO * med_h else " "
                    )
                parts.append(b.text.strip())
                prev = b
            out.append("".join(parts))
        
        return "\n".join(out)
    

    @staticmethod
    def _iter_pdf_pages(
        path: Path, 
        dpi: int, 
        prefer_text_layer: bool, 
        min_words: int = 15
    ):
        try:
            import pymupdf as fitz
        except ImportError:
            try:
                import fitz
            except ImportError as exc:
                raise ImportError(
                    "PDF input needs PyMuPDF: pip install pymupdf"
                ) from exc
        import numpy as np
        
        doc = fitz.open(str(path))
        try:
            for page in doc:
                if prefer_text_layer:
                    words = page.get_text("words")
                    if len(words) >= min_words:
                        yield "words", [
                            Block(w[0], w[1], w[4], 1.0, w[2] - w[0], w[3] - w[1]) 
                            for w in words if w[4].strip()
                        ]
                        continue
                    zoom = dpi / 72.0
                    pix = page.get_pixmap(
                        matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False
                    )
                    arr = np.frombuffer(
                        pix.samples, dtype=np.uint8
                    ).reshape(pix.height, pix.width, 3)
                    
                    yield "image", np.ascontiguousarray(arr[:, :, ::-1])  # RGB -> BGR
        finally:
            doc.close()
            

    def extract_text_from_bill(
        self,
        file_path: str,
        min_confidence: float = 0.3,
        pdf_dpi: int = 250,
        prefer_pdf_text_layer: bool = True,
    ) -> str:
        """
        OCR a bill (JPG/PNG/... or PDF) with PaddleOCR and return clean, line-ordered text.

        * PDFs with an embedded text layer (most e-invoices) are read directly - no OCR needed.
        * Scanned PDF pages are rasterised at `pdf_dpi` and OCR'd.
        * Table columns are separated by " | " in the returned text.
        """
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {file_path}")
        ext = path.suffix.lower()
        
        pages: List[str] = []
        if ext == ".pdf":
            for kind, payload in self._iter_pdf_pages(
                path=path,
                dpi=pdf_dpi,
                prefer_text_layer=prefer_pdf_text_layer
            ):
                if kind == "words":
                    pages.append(self.blocks_to_text(
                        blocks=payload
                    ))
                else:
                    blocks = [
                        b for b in self.ocr_image(image_path=payload)
                        if b.conf >= min_confidence
                    ]
                    pages.append(self.blocks_to_text(
                        blocks=blocks
                    ))
        elif ext in IMAGE_EXTS:
            blocks = [
                b for b in self.ocr_image(image_path=str(path))
                if b.conf >= min_confidence
            ]
            pages.append(self.blocks_to_text(
                blocks=blocks
            ))
        else:
            raise ValueError(f"Unsupported file type '{ext}'. Use JPG, PNG or PDF.")
        
        return "\n\n".join(p for p in pages if p.strip())

        
ocr_instance: Optional[OCR] = None
def get_ocr(lang = "en") -> OCR:
    global ocr_instance
    if ocr_instance is None:
        ocr_instance = OCR(lang=lang)
    return ocr_instance        

