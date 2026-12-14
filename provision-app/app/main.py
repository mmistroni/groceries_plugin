import os
import logging
from contextlib import asynccontextmanager
from datetime import datetime, date
from typing import Optional

from fastapi import FastAPI, Depends, Request, Form, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import extract
from sqlalchemy.orm import Session

from collections import defaultdict
from fastapi.encoders import jsonable_encoder
from .config import settings
from .database import get_db, SessionLocal
from contextlib import asynccontextmanager
from fastapi import FastAPI
from .database import engine, SessionLocal, Base, seed_database
from .models import ExpenseEntry, ScheduledRule
from .enums import ExpenseTypeEnum
from .schemas import ExpenseCreate, ExpenseUpdate, ScheduledRuleCreate, ScheduledRuleUpdate
from . import crud
from .scheduler import process_scheduled_insertions, run_startup_catchup

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("startup_scheduler")


def run_catchup_rules():
    """Checks database for active rules due today or missed earlier this month using a synchronous DB session."""
    today = date.today()
    logger.info(f"Running startup rule catch-up check as of current date: {today}")

    db = SessionLocal()
    try:
        inserted = run_startup_catchup(db)
        logger.info(f"Catch-up complete. Processed {len(inserted)} rule(s).")
    except Exception as e:
        logger.error(f"Error during startup rule execution: {e}")
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    import traceback
    try:
        print("Starting up: Creating database tables...")
        Base.metadata.create_all(bind=engine)
        
        # Optional: Uncomment if seeding is needed
        # db = SessionLocal()
        # try:
        #     seed_database(db)
        # finally:
        #     db.close()
            
        print("Starting up: Running catchup rules...")
        run_catchup_rules()
        
    except Exception as e:
        print("CRITICAL ERROR during startup lifespan:")
        traceback.print_exc()
        raise e  # Re-raise so FastAPI stops instead of running in a broken state
        
    yield
    
    print("Shutting down application...")



app = FastAPI(title=settings.PROJECT_NAME, lifespan=lifespan)

# Setup Jinja2 templates relative to file directory
current_dir = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(current_dir, "templates"))

# Inject template context globals
templates.env.globals["settings"] = settings
templates.env.globals["datetime"] = datetime
templates.env.globals["ExpenseTypeEnum"] = ExpenseTypeEnum





# --- UI PAGES ROUTING ---
def build_dashboard_charts(db: Session) -> tuple[dict, dict]:
    """Builds monthly category spending trends and balance progress payloads."""
    all_entries = (
        db.query(ExpenseEntry)
        .filter(ExpenseEntry.date.isnot(None))
        .order_by(ExpenseEntry.date.asc(), ExpenseEntry.id.asc())
        .all()
    )

    months_seen: list[str] = []
    month_set: set[str] = set()
    category_month_spend: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_net_change: dict[str, float] = defaultdict(float)

    balance_labels: list[str] = []
    cumulative_series: list[float] = []
    running_balance = 0.0

    for entry in all_entries:
        dt = entry.date if isinstance(entry.date, datetime) else datetime.combine(entry.date, datetime.min.time())
        month_key = dt.strftime("%Y-%m")
        if month_key not in month_set:
            month_set.add(month_key)
            months_seen.append(month_key)

        amt = float(entry.amount or 0.0)
        monthly_net_change[month_key] += amt

        # Track spending (negative amounts) by category enum value
        if amt < 0:
            cat = ExpenseTypeEnum.from_code(entry.expense_type) or ExpenseTypeEnum.OTHER
            category_month_spend[int(cat.value)][month_key] += round(abs(amt), 2)

        # Track running balance across chronological entries
        running_balance = round(running_balance + amt, 2)
        balance_labels.append(dt.strftime("%Y-%m-%d"))
        cumulative_series.append(running_balance)

    # Sort categories consistently by enum value
    active_cat_ids = sorted(category_month_spend.keys())
    palette = [
        "#6366f1", "#f59e0b", "#06b6d4", "#10b981", "#a855f7",
        "#ec4899", "#3b82f6", "#84cc16", "#f97316", "#14b8a6",
    ]

    datasets = []
    for idx, cat_val in enumerate(active_cat_ids):
        cat_enum = ExpenseTypeEnum.from_code(cat_val) or ExpenseTypeEnum.OTHER
        color = palette[idx % len(palette)]
        datasets.append({
            "label": cat_enum.display_name,
            "data": [round(category_month_spend[cat_val].get(m, 0.0), 2) for m in months_seen],
            "borderColor": color,
            "backgroundColor": color,
            "tension": 0.3,
            "fill": False,
            "pointRadius": 3,
        })

    category_chart_data = {
        "labels": months_seen,
        "datasets": datasets,
    }

    balance_chart_data = {
        "labels": balance_labels,
        "cumulative": cumulative_series,
        "monthlyLabels": months_seen,
        "monthlyNet": [round(monthly_net_change[m], 2) for m in months_seen],
    }

    return jsonable_encoder(category_chart_data), jsonable_encoder(balance_chart_data)


@app.get("/", response_class=HTMLResponse)
async def read_dashboard(request: Request, db: Session = Depends(get_db)):
    today = date.today()
    expenses = db.query(ExpenseEntry).filter(
        extract('year', ExpenseEntry.date) == today.year,
        extract('month', ExpenseEntry.date) == today.month
    ).all()
    
    total_spent = sum(e.amount for e in expenses if e.amount < 0)
    total_income = sum(e.amount for e in expenses if e.amount > 0)
    all_amounts = [amt for (amt,) in db.query(ExpenseEntry.amount).all()]
    net_balance = sum(all_amounts)

    category_chart_data, balance_chart_data = build_dashboard_charts(db)


    rules = db.query(ScheduledRule).filter(ScheduledRule.is_active == True).all()
    active_dd_count = sum(1 for r in rules if r.rule_type == 'direct_debit')
    active_dd_total = sum(r.amount for r in rules if r.rule_type == 'direct_debit')
    lump_sum_total = sum(r.amount for r in rules if r.rule_type == 'lump_sum')
    
    recent = db.query(ExpenseEntry).order_by(ExpenseEntry.date.desc()).limit(5).all()
    
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "title": "Dashboard",
            "active_page": "dashboard",
            "total_spent_this_month": total_spent,
            "active_dd_count": active_dd_count,
            "active_dd_total": active_dd_total,
            "lump_sum_total": lump_sum_total,
            "net_balance": net_balance,
            "recent_expenses": recent,
            "ExpenseTypeEnum": ExpenseTypeEnum,
            "category_chart_data": category_chart_data,
            "balance_chart_data": balance_chart_data,
        }
    )


@app.get("/expenses", response_class=HTMLResponse)
async def read_expenses(request: Request, db: Session = Depends(get_db)):
    expenses = crud.get_expenses(db, limit=100)
    return templates.TemplateResponse(
        request=request,
        name="expenses.html",
        context={
            "title": "Expenses Log",
            "active_page": "expenses",
            "expenses": expenses,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.get("/bulk-upload", response_class=HTMLResponse)
async def read_bulk_upload(request: Request, db: Session = Depends(get_db)):
    rules = crud.get_scheduled_rules(db, active_only=True)
    today = date.today()
    return templates.TemplateResponse(
        request=request,
        name="bulk_upload.html",
        context={
            "title": "Bulk Upload",
            "active_page": "bulk-upload",
            "rules": rules,
            "current_month": today.month,
            "current_year": today.year,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.get("/admin-settings", response_class=HTMLResponse)
async def read_admin_settings(request: Request, db: Session = Depends(get_db)):
    rules = crud.get_scheduled_rules(db)
    return templates.TemplateResponse(
        request=request,
        name="admin_settings.html",
        context={
            "title": "Scheduled Rules Configuration",
            "active_page": "admin-settings",
            "rules": rules,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


# --- HTMX / AJAX CRUD ROUTES ---

@app.get("/expenses/search", response_class=HTMLResponse)
@app.get("/expenses/search", response_class=HTMLResponse)
async def search_expenses(
    request: Request,
    search: Optional[str] = None,
    user_filter: Optional[str] = None,
    category_filter: Optional[str] = None,
    db: Session = Depends(get_db)
):
    clean_search = search.strip() if search else None
    clean_user = user_filter.strip() if user_filter else None
    category_id = int(category_filter) if category_filter and category_filter.strip().isdigit() else None

    expenses = crud.get_expenses(
        db,
        search=clean_search,
        user=clean_user,
        expense_type=category_id
    )

    if not expenses:
        return "<tr><td colspan='6' class='py-12 text-center text-slate-500'><i class='fa-solid fa-receipt text-4xl mb-3 block'></i>No matching expenses found.</td></tr>"
        
    html = ""
    for expense in expenses:
        html += templates.get_template("partials/expense_row.html").render({
            "expense": expense,
            "ExpenseTypeEnum": ExpenseTypeEnum
        })
    return html

@app.get("/expenses/new", response_class=HTMLResponse)
async def new_expense_form(request: Request):
    today_str = date.today().strftime('%Y-%m-%d')
    return templates.TemplateResponse(
        request=request,
        name="partials/expense_form.html",
        context={
            "expense": None,
            "today_str": today_str,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.post("/expenses/new", response_class=HTMLResponse)
async def create_expense_endpoint(
    request: Request,
    description: str = Form(...),
    amount: float = Form(...),
    date: str = Form(...),
    user: str = Form(...),
    expense_type: Optional[int] = Form(None),
    db: Session = Depends(get_db)
):
    dt = datetime.strptime(date, "%Y-%m-%d")
    expense_in = ExpenseCreate(
        description=description,
        amount=amount,
        date=dt,
        user=user,
        expense_type=expense_type
    )
    expense = crud.create_expense(db, expense_in)
    return templates.TemplateResponse(
        request=request, 
        name="partials/expense_row.html", 
        context={
            "expense": expense,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.get("/expenses/{expense_id}", response_class=HTMLResponse)
async def get_expense_row(request: Request, expense_id: int, db: Session = Depends(get_db)):
    expense = crud.get_expense(db, expense_id)
    return templates.TemplateResponse(
        request=request, 
        name="partials/expense_row.html", 
        context={
            "expense": expense,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )



@app.post("/expenses/quick", response_class=HTMLResponse)
async def quick_add_endpoint(
    request: Request,
    description: str = Form(...),
    amount: float = Form(...),
    date: str = Form(...),
    user: str = Form(...),
    expense_type: Optional[int] = Form(None),
    db: Session = Depends(get_db)
):
    dt = datetime.strptime(date, "%Y-%m-%d")
    expense_in = ExpenseCreate(
        description=description,
        amount=amount,
        date=dt,
        user=user,
        expense_type=expense_type
    )
    expense = crud.create_expense(db, expense_in)
    return templates.get_template("partials/expense_row.html").render({
        "expense": expense,
        "ExpenseTypeEnum": ExpenseTypeEnum
    })


@app.get("/expenses/{expense_id}/edit", response_class=HTMLResponse)
async def edit_expense_form(request: Request, expense_id: int, db: Session = Depends(get_db)):
    expense = crud.get_expense(db, expense_id)
    return templates.TemplateResponse(
        request=request, 
        name="partials/expense_form.html", 
        context={
            "expense": expense,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.post("/expenses/{expense_id}/edit", response_class=HTMLResponse)
async def update_expense_endpoint(
    request: Request,
    expense_id: int,
    description: str = Form(...),
    amount: float = Form(...),
    date: str = Form(...),
    user: str = Form(...),
    expense_type: Optional[int] = Form(None),
    db: Session = Depends(get_db)
):
    dt = datetime.strptime(date, "%Y-%m-%d")
    expense_in = ExpenseUpdate(
        description=description,
        amount=amount,
        date=dt,
        user=user,
        expense_type=expense_type
    )
    expense = crud.update_expense(db, expense_id, expense_in)
    return templates.TemplateResponse(
        request=request, 
        name="partials/expense_row.html", 
        context={
            "expense": expense,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.delete("/expenses/{expense_id}", response_class=HTMLResponse)
async def delete_expense_endpoint(expense_id: int, db: Session = Depends(get_db)):
    crud.delete_expense(db, expense_id)
    return Response(status_code=200)


# --- BULK PROVISIONING ROUTE ---

@app.post("/bulk-upload/submit", response_class=HTMLResponse)
async def submit_bulk_upload(
    request: Request,
    target_month: int = Form(...),
    target_year: int = Form(...),
    db: Session = Depends(get_db)
):
    form_data = await request.form()
    inserted = []
    active_rules = crud.get_scheduled_rules(db, active_only=True)
    
    for rule in active_rules:
        is_enabled = form_data.get(f"rule_enabled_{rule.id}") == "true"
        if is_enabled:
            custom_amount_str = form_data.get(f"rule_amount_{rule.id}")
            amount = float(custom_amount_str) if custom_amount_str else rule.amount
            
            day = min(rule.day_of_month, 28)
            try:
                upload_date = date(target_year, target_month, rule.day_of_month)
            except ValueError:
                if target_month == 2:
                    upload_date = date(target_year, 2, 28)
                elif target_month in [4, 6, 9, 11] and rule.day_of_month == 31:
                    upload_date = date(target_year, target_month, 30)
                else:
                    upload_date = date(target_year, target_month, 28)
            
            expense_in = ExpenseCreate(
                amount=amount,
                date=datetime.combine(upload_date, datetime.min.time()),
                description=f"{rule.description} (Bulk Provisioned)",
                user=rule.user,
                expense_type=rule.expense_type
            )
            db_exp = crud.create_expense(db, expense_in)
            inserted.append(db_exp)
            
    month_name = datetime(2026, target_month, 1).strftime('%B')
    
    html = f"""
    <div class="glass-card border border-brand-500/30 bg-brand-500/5 rounded-2xl p-5 mb-6 animate-fade-in">
        <div class="flex items-center gap-3 text-brand-400 mb-3 font-semibold">
            <i class="fa-solid fa-circle-check text-lg"></i>
            <span>Bulk Provisioning Completed!</span>
        </div>
    """
    
    if inserted:
        html += f"""
        <p class="text-xs text-slate-300 mb-3">Batch uploaded <strong>{len(inserted)}</strong> expense entry(ies) for {month_name} {target_year}:</p>
        <ul class="space-y-1 text-xs font-mono text-slate-400 list-disc list-inside">
        """
        for exp in inserted:
            html += f"<li>{exp.date.strftime('%Y-%m-%d')} : {exp.description} ({exp.user}) - £{abs(exp.amount):.2f}</li>"
        html += "</ul>"
    else:
        html += """
        <p class="text-xs text-rose-400">No items were selected or processed. Adjust rules and try again.</p>
        """
        
    html += "</div>"
    return html


# --- ADMIN SETTINGS RULES CRUD ---

@app.get("/admin-settings/rules/new", response_class=HTMLResponse)
async def new_rule_form(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="partials/rule_form.html",
        context={
            "rule": None,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.post("/admin-settings/rules/new", response_class=HTMLResponse)
async def create_rule_endpoint(
    request: Request,
    description: str = Form(...),
    rule_type: str = Form(...),
    day_of_month: int = Form(...),
    amount: float = Form(...),
    user: str = Form(...),
    expense_type: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    form_data = await request.form()
    active_val = form_data.get("is_active") == "true"
    category_id = int(expense_type) if expense_type and expense_type.isdigit() else None
    
    rule_in = ScheduledRuleCreate(
        description=description,
        rule_type=rule_type,
        day_of_month=day_of_month,
        amount=amount,
        user=user,
        expense_type=category_id,
        is_active=active_val
    )
    rule = crud.create_scheduled_rule(db, rule_in)
    
    return templates.TemplateResponse(
        request=request, 
        name="partials/rule_row.html", 
        context={
            "rule": rule,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.get("/admin-settings/rules/{rule_id}", response_class=HTMLResponse)
async def get_rule_row(request: Request, rule_id: int, db: Session = Depends(get_db)):
    rule = crud.get_scheduled_rule(db, rule_id)
    return templates.TemplateResponse(
        request=request, 
        name="partials/rule_row.html", 
        context={
            "rule": rule,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.get("/admin-settings/rules/{rule_id}/edit", response_class=HTMLResponse)
async def edit_rule_form(request: Request, rule_id: int, db: Session = Depends(get_db)):
    rule = crud.get_scheduled_rule(db, rule_id)
    # Render modal partial for editing
    return templates.TemplateResponse(
        request=request, 
        name="partials/edit_rule_modal.html", 
        context={
            "rule": rule,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.post("/admin-settings/rules/{rule_id}/edit", response_class=HTMLResponse)
async def update_rule_endpoint(
    request: Request,
    rule_id: int,
    description: str = Form(...),
    rule_type: str = Form(...),
    day_of_month: int = Form(...),
    amount: float = Form(...),
    user: str = Form(...),
    expense_type: Optional[int] = Form(None),
    db: Session = Depends(get_db)
):
    form_data = await request.form()
    active_val = form_data.get("is_active") == "true"
    
    rule_in = ScheduledRuleUpdate(
        description=description,
        rule_type=rule_type,
        day_of_month=day_of_month,
        amount=amount,
        user=user,
        expense_type=expense_type,
        is_active=active_val
    )
    rule = crud.update_scheduled_rule(db, rule_id, rule_in)
    return templates.TemplateResponse(
        request=request, 
        name="partials/rule_row.html", 
        context={
            "rule": rule,
            "ExpenseTypeEnum": ExpenseTypeEnum
        }
    )


@app.delete("/admin-settings/rules/{rule_id}", response_class=HTMLResponse)
async def delete_rule_endpoint(rule_id: int, db: Session = Depends(get_db)):
    crud.delete_scheduled_rule(db, rule_id)
    return Response(status_code=200)


@app.post("/admin-settings/run-scheduler", response_class=HTMLResponse)
async def simulate_scheduler(request: Request, db: Session = Depends(get_db)):
    inserted = process_scheduled_insertions(db)
    
    html = f"""
    <div class="glass-card border border-emerald-500/30 bg-emerald-500/5 rounded-2xl p-5 mb-6 animate-fade-in">
        <div class="flex items-center gap-3 text-emerald-400 mb-3 font-semibold">
            <i class="fa-solid fa-circle-check text-lg"></i>
            <span>Scheduler Run Completed Successfully!</span>
        </div>
    """
    
    if inserted:
        html += f"""
        <p class="text-xs text-slate-300 mb-3">Processed and inserted <strong>{len(inserted)}</strong> automated expense(s) for today ({date.today().strftime('%Y-%m-%d')}):</p>
        <ul class="space-y-1 text-xs font-mono text-slate-400 list-disc list-inside">
        """
        for exp in inserted:
            html += f"<li>{exp.date.strftime('%Y-%m-%d')} : {exp.description} ({exp.user}) - £{abs(exp.amount):.2f}</li>"
        html += "</ul>"
    else:
        html += """
        <p class="text-xs text-slate-400">All scheduled rules are already up-to-date for the current month. No new expenses were inserted.</p>
        """
        
    html += "</div>"
    return html