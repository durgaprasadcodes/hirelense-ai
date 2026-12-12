
import os
import json
import uuid
import logging

from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from dotenv import load_dotenv
from sqlalchemy.orm import Session

from fastapi import (
    UploadFile,
    File,
    Form,
    HTTPException,
    APIRouter,
    Request,
    Depends,
    Query,
)

from langchain_groq import ChatGroq

from database import get_db
from schemas.schema import Resume
from models.model import Resumes, Users
from config import limiter, SYSTEM_PROMPT, supabase
from tokens.get_user_info import get_user_info


# ============================================================
# 1. CONFIGURATION
# ============================================================

load_dotenv()

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

MAX_FILE_SIZE = 10 * 1024 * 1024

BUCKET_NAME = "resumes"


# ============================================================
# 2. LOGGING CONFIGURATION
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format=(
        "%(asctime)s | %(levelname)s | "
        "%(name)s | %(message)s"
    ),
)

logger = logging.getLogger("hirelense.resume")


# ============================================================
# 3. LLM CONFIGURATION
# ============================================================

LLM = ChatGroq(
    model="qwen/qwen3.8-27b",
    temperature=0.3,
    max_retries=5,
    api_key=GROQ_API_KEY,
)


# ============================================================
# 4. ROUTER
# ============================================================

agent_router = APIRouter(
    tags=["Hirelense Resume Parser"],
    prefix="/hirelense",
)


# ============================================================
# 5. PDF TEXT EXTRACTION
# ============================================================

def get_text(file_bytes: bytes) -> str:

    logger.info("PDF extraction started")

    doc = None

    try:
        doc = pymupdf.open(
            stream=file_bytes,
            filetype="pdf",
        )

        logger.info(
            "PDF opened successfully | Pages: %s",
            len(doc),
        )

        text_parts = []

        for page_number, page in enumerate(doc, start=1):

            page_text = page.get_text("text")

            text_parts.append(page_text)

            logger.debug(
                "Extracted page %s | Characters: %s",
                page_number,
                len(page_text),
            )

        extracted_text = "\n".join(text_parts).strip()

        logger.info(
            "PDF extraction completed | Total characters: %s",
            len(extracted_text),
        )

        if not extracted_text:
            raise HTTPException(
                status_code=422,
                detail=(
                    "No extractable text found in this PDF. "
                    "The document may be scanned or image-based."
                ),
            )

        return extracted_text

    except HTTPException:
        raise

    except Exception:
        logger.exception("PDF EXTRACTION FAILED")
        raise

    finally:
        if doc is not None:
            doc.close()


# ============================================================
# 6. GROQ RESUME ANALYSIS
# ============================================================

def analyze_resume_vs_jd_groq(
    structured_llm,
    resume_text: str,
    jd_text: str,
) -> dict:

    logger.info("Groq resume analysis started")

    try:

        system_prompt = SYSTEM_PROMPT

        system_prompt += (
            "\n\nReturn ONLY a JSON object matching "
            "this JSON schema:\n"
            + json.dumps(Resume.model_json_schema())
        )

        messages = [
            ("system", system_prompt),
            (
                "human",
                f"JOB DESCRIPTION:\n{jd_text}\n\n"
                f"RESUME TEXT:\n{resume_text}",
            ),
        ]

        logger.info(
            "Sending request to Groq | Resume characters: %s | JD characters: %s",
            len(resume_text),
            len(jd_text),
        )

        result = structured_llm.invoke(messages)

        logger.info("Groq response received successfully")

        # Ensure we return a JSON-compatible dictionary.
        if isinstance(result, Resume):
            parsed_result = result

        else:
            parsed_result = Resume.model_validate(result)

        result_dict = parsed_result.model_dump(mode="json")

        logger.info("Structured resume output validated successfully")

        return result_dict

    except Exception:
        logger.exception("GROQ RESUME ANALYSIS FAILED")
        raise


# ============================================================
# 7. RESUME UPLOAD AND ANALYSIS ENDPOINT
# ============================================================

@agent_router.post("/upload_resume")
@limiter.limit("3/minutes")
async def upload_resume(
    request: Request,
    user_id: uuid.UUID = Query(...),
    jd: str = Form(default=""),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_user_info),
):

    request_id = uuid.uuid4().hex[:12]

    stage = "INITIALIZATION"

    logger.info(
        "[%s] Resume upload request received | Endpoint: %s",
        request_id,
        request.url.path,
    )

    storage_path = None
    file_bytes = None

    try:

        # ----------------------------------------------------
        # STEP 1: AUTHENTICATION
        # ----------------------------------------------------

        stage = "AUTHENTICATION"

        logger.info("[%s] Checking authenticated user", request_id)

        if not current_user or not current_user.get("id"):
            raise HTTPException(
                status_code=401,
                detail="Authentication required",
            )

        authenticated_user_id = uuid.UUID(
            str(current_user["id"])
        )

        if user_id != authenticated_user_id:
            raise HTTPException(
                status_code=403,
                detail="User ID does not match authenticated user",
            )

        # Always use the verified identity.
        user_uuid = authenticated_user_id

        logger.info(
            "[%s] Authentication successful",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 2: JOB DESCRIPTION VALIDATION
        # ----------------------------------------------------

        stage = "JOB_DESCRIPTION_VALIDATION"

        if not jd.strip():

            raise HTTPException(
                status_code=400,
                detail="Job description is required",
            )

        logger.info(
            "[%s] Job description validated | Characters: %s",
            request_id,
            len(jd),
        )

        # ----------------------------------------------------
        # STEP 3: FILE VALIDATION
        # ----------------------------------------------------

        stage = "FILE_VALIDATION"

        filename = Path(file.filename or "").name

        extension = Path(filename).suffix.lower()

        if extension != ".pdf":

            raise HTTPException(
                status_code=400,
                detail="Only PDF files are allowed",
            )

        logger.info(
            "[%s] File accepted for validation | Filename: %s",
            request_id,
            filename,
        )

        # ----------------------------------------------------
        # STEP 4: READ FILE
        # ----------------------------------------------------

        stage = "FILE_READING"

        logger.info("[%s] Reading uploaded PDF", request_id)

        # Read one extra byte to detect oversized uploads.
        file_bytes = await file.read(MAX_FILE_SIZE + 1)

        actual_file_size = len(file_bytes)

        logger.info(
            "[%s] File read completed | Size: %s bytes",
            request_id,
            actual_file_size,
        )

        if actual_file_size == 0:

            raise HTTPException(
                status_code=400,
                detail="Uploaded file is empty",
            )

        if actual_file_size > MAX_FILE_SIZE:

            raise HTTPException(
                status_code=413,
                detail="File size exceeds 10MB",
            )

        # ----------------------------------------------------
        # STEP 5: PDF SIGNATURE VALIDATION
        # ----------------------------------------------------

        stage = "PDF_SIGNATURE_VALIDATION"

        if not file_bytes.startswith(b"%PDF-"):

            raise HTTPException(
                status_code=400,
                detail="Invalid PDF file signature",
            )

        logger.info(
            "[%s] PDF signature validated",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 6: EXTRACT PDF TEXT
        # ----------------------------------------------------

        stage = "PDF_EXTRACTION"

        resume_text = get_text(file_bytes)

        logger.info(
            "[%s] PDF text extraction successful",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 7: GROQ ANALYSIS
        # ----------------------------------------------------

        stage = "GROQ_ANALYSIS"

        logger.info(
            "[%s] Initializing structured Groq output",
            request_id,
        )

        structured_llm = LLM.with_structured_output(Resume)

        result = analyze_resume_vs_jd_groq(
            structured_llm=structured_llm,
            resume_text=resume_text,
            jd_text=jd.strip(),
        )

        logger.info(
            "[%s] Resume analysis completed successfully",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 8: SUPABASE STORAGE
        # ----------------------------------------------------

        stage = "SUPABASE_UPLOAD"

        storage_path = (
            f"{user_uuid}/{uuid.uuid4()}.pdf"
        )

        logger.info(
            "[%s] Uploading PDF to Supabase | Bucket: %s",
            request_id,
            BUCKET_NAME,
        )

        upload_response = (
            supabase.storage
            .from_(BUCKET_NAME)
            .upload(
                path=storage_path,
                file=file_bytes,
                file_options={
                    "content-type": "application/pdf",
                    "upsert": False,
                },
            )
        )

        logger.info(
            "[%s] Supabase upload completed",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 9: DATABASE OPERATION
        # ----------------------------------------------------

        stage = "DATABASE_OPERATION"

        logger.info(
            "[%s] Checking existing resume record",
            request_id,
        )

        resume_record = (
            db.query(Resumes)
            .filter(
                Resumes.resume_name == filename,
                Resumes.user_id == user_uuid,
            )
            .first()
        )

        if resume_record:

            logger.info(
                "[%s] Existing resume record found; updating timestamp",
                request_id,
            )

            resume_record.uploaded_at = datetime.now(
                timezone.utc
            )

        else:

            logger.info(
                "[%s] Creating new resume database record",
                request_id,
            )

            resume_record = Resumes(
                resume_name=filename,
                user_id=user_uuid,
            )

            db.add(resume_record)

        # ----------------------------------------------------
        # STEP 10: COMMIT TRANSACTION
        # ----------------------------------------------------

        stage = "DATABASE_COMMIT"

        logger.info(
            "[%s] Committing database transaction",
            request_id,
        )

        db.commit()

        db.refresh(resume_record)

        logger.info(
            "[%s] Database transaction committed successfully",
            request_id,
        )

        # ----------------------------------------------------
        # STEP 11: SUCCESS RESPONSE
        # ----------------------------------------------------

        logger.info(
            "[%s] RESUME PROCESSING COMPLETED SUCCESSFULLY",
            request_id,
        )

        return {
            "success": True,
            "message": "File uploaded and analyzed successfully",
            "filename": filename,
            "result": result,
            "storage_path": storage_path,
            "request_id": request_id,
        }

    # ========================================================
    # ERROR HANDLING
    # ========================================================

    except HTTPException as exc:

        db.rollback()

        logger.warning(
            "[%s] HTTP ERROR | Stage: %s | Status: %s | Detail: %s",
            request_id,
            stage,
            exc.status_code,
            exc.detail,
        )

        raise

    except Exception as exc:

        db.rollback()

        # This prints the COMPLETE Python traceback in Render.
        logger.exception(
            "[%s] RESUME PROCESSING FAILED | Stage: %s | Error: %s",
            request_id,
            stage,
            str(exc),
        )

        raise HTTPException(
            status_code=500,
            detail=(
                f"Resume processing failed at stage: {stage}. "
                f"Request ID: {request_id}"
            ),
        ) from exc

    finally:

        # Close the uploaded file.
        try:
            await file.close()

        except Exception:
            logger.exception(
                "[%s] Failed to close uploaded file",
                request_id,
            )


# ============================================================
# 8. GET USER RESUMES
# ============================================================

@agent_router.get("/get_resumes")
async def get_upload_resume(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=5, ge=1, le=5),
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_user_info),
):

    request_id = uuid.uuid4().hex[:12]

    try:

        logger.info(
            "[%s] Fetching resumes for authenticated user",
            request_id,
        )

        user_id = uuid.UUID(
            str(current_user["id"])
        )

        user = (
            db.query(Users)
            .filter(Users.id == user_id)
            .first()
        )

        if not user:

            raise HTTPException(
                status_code=404,
                detail="User not found",
            )

        resumes_query = (
            db.query(Resumes)
            .filter(Resumes.user_id == user_id)
        )

        total_resumes = resumes_query.count()

        resumes = (
            resumes_query
            .order_by(Resumes.uploaded_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        logger.info(
            "[%s] Retrieved %s resumes successfully",
            request_id,
            len(resumes),
        )

        return {
            "success": True,
            "member_since": (
                user.created_at.isoformat()
                if user.created_at
                else None
            ),
            "total_resumes": total_resumes,
            "page": page,
            "page_size": page_size,
            "total_pages": max(
                1,
                (total_resumes + page_size - 1) // page_size,
            ),
            "resumes": [
                {
                    "id": str(resume.id),
                    "resume_name": resume.resume_name,
                    "uploaded_at": (
                        resume.uploaded_at.isoformat()
                        if resume.uploaded_at
                        else None
                    ),
                }
                for resume in resumes
            ],
        }

    except HTTPException:
        raise

    except Exception:

        logger.exception(
            "[%s] FAILED TO FETCH USER RESUMES",
            request_id,
        )

        raise HTTPException(
            status_code=500,
            detail="Failed to fetch resumes",
        )
