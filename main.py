from fastapi import FastAPI, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import select, func
from datetime import datetime, date, time, timedelta
from .database import Base, engine, get_db
from . import models as m, schemas as s
from .security import hash_password, verify_password, issue_token, current_user, require_roles
Base.metadata.create_all(bind=engine)
app = FastAPI(title="Company Management — Full Management", version="2.0.0")

def currency_ok(code):
    if code not in ("AFN", "USD"): raise HTTPException(400, "Currency must be AFN or USD")

@app.get("/")
def home():
    return {"message":"Company management API", "currencies":["AFN","USD"], "docs":"/docs"}

@app.post("/auth/setup")
def setup(data:s.SetupIn, db:Session=Depends(get_db)):
    if db.scalar(select(m.User.id)):
        raise HTTPException(409, "Owner account has already been created")
    user=m.User(username=data.username, password_hash=hash_password(data.password),
                full_name=data.full_name, role="owner")
    db.add(user); db.commit()
    return {"message":"Owner account created. Sign in at /auth/login."}

@app.post("/auth/login")
def login(data:s.LoginIn, db:Session=Depends(get_db)):
    user=db.scalar(select(m.User).where(m.User.username==data.username, m.User.active==True))
    if not user or not verify_password(data.password, user.password_hash):
        raise HTTPException(401, "Incorrect username or password")
    return {"access_token":issue_token(user), "token_type":"bearer", "role":user.role}

@app.get("/staff")
def staff(db:Session=Depends(get_db), user=Depends(require_roles("owner","manager"))):
    return [{"id":u.id,"username":u.username,"full_name":u.full_name,"role":u.role,"active":u.active}
            for u in db.scalars(select(m.User).order_by(m.User.id)).all()]

@app.post("/staff")
def create_staff(data:s.StaffIn, db:Session=Depends(get_db), user=Depends(require_roles("owner"))):
    if db.scalar(select(m.User).where(m.User.username==data.username)):
        raise HTTPException(409, "Username already exists")
    obj=m.User(username=data.username,password_hash=hash_password(data.password),
               full_name=data.full_name,role=data.role)
    db.add(obj); db.commit(); db.refresh(obj)
    return {"id":obj.id,"username":obj.username,"full_name":obj.full_name,"role":obj.role}

@app.patch("/staff/{staff_id}/deactivate")
def deactivate_staff(staff_id:int, db:Session=Depends(get_db), user=Depends(require_roles("owner"))):
    obj=db.get(m.User,staff_id)
    if not obj: raise HTTPException(404,"Staff member not found")
    if obj.id==user.id: raise HTTPException(400,"You cannot deactivate your own account")
    obj.active=False; db.commit()
    return {"message":"Account deactivated","staff_id":staff_id}

@app.post("/customers")
def add_customer(data:s.CustomerIn, db:Session=Depends(get_db), user=Depends(require_roles("owner","manager","employee"))):
    obj=m.Customer(**data.model_dump()); db.add(obj); db.commit(); db.refresh(obj); return obj

@app.get("/customers")
def customers(db:Session=Depends(get_db), user=Depends(require_roles("owner","manager","employee"))):
    return db.scalars(select(m.Customer).order_by(m.Customer.name)).all()

@app.post("/products")
def add_product(data:s.ProductIn, db:Session=Depends(get_db), user=Depends(require_roles("owner","manager"))):
    if db.scalar(select(m.Product).where(m.Product.sku==data.sku)): raise HTTPException(409,"SKU already exists")
    obj=m.Product(**data.model_dump()); db.add(obj); db.commit(); db.refresh(obj); return obj

@app.get("/products")
def products(db:Session=Depends(get_db), user=Depends(require_roles("owner","manager","employee"))):
    return db.scalars(select(m.Product).order_by(m.Product.name)).all()

@app.post("/sales")
def create_sale(data:s.SaleIn, db:Session=Depends(get_db), user=Depends(require_roles("owner","manager","employee"))):
    currency_ok(data.currency)
    if data.customer_id and not db.get(m.Customer,data.customer_id): raise HTTPException(404,"Customer not found")
    subtotal=0.0; cost_total=0.0; resolved=[]
    for line in data.items:
        p=db.get(m.Product,line.product_id)
        if not p: raise HTTPException(404,f"Product {line.product_id} not found")
        if p.stock < line.quantity: raise HTTPException(400,f"Insufficient stock for {p.name}")
        price=p.sale_price if line.unit_price is None else line.unit_price
        line_total=round(price*line.quantity,2); cost=round(p.purchase_price*line.quantity,2)
        subtotal+=line_total; cost_total+=cost; resolved.append((p,line.quantity,price,line_total))
    subtotal=round(subtotal,2); cost_total=round(cost_total,2)
    if data.discount>subtotal: raise HTTPException(400,"Discount cannot exceed subtotal")
    total=round(subtotal-data.discount,2)
    if data.paid>total: raise HTTPException(400,"Initial payment cannot exceed total")
    invoice=f"INV-{datetime.utcnow():%Y%m%d%H%M%S%f}"
    sale=m.Sale(invoice_no=invoice,customer_id=data.customer_id,employee_id=user.id,currency=data.currency,
                subtotal=subtotal,discount=data.discount,total=total,cost_total=cost_total,
                paid=data.paid,balance=round(total-data.paid,2),note=data.note)
    db.add(sale); db.flush()
    for p,qty,price,line_total in resolved:
        p.stock-=qty
        db.add(m.SaleItem(sale_id=sale.id,product_id=p.id,product_name=p.name,quantity=qty,
                          unit_price=price,unit_cost=p.purchase_price,line_total=line_total))
    if data.paid:
        db.add(m.Payment(sale_id=sale.id,amount=data.paid,currency=data.currency,method="cash",note="Initial payment"))
    db.commit(); db.refresh(sale)
    return receipt_data(sale.id,db)

def receipt_data(sale_id,db):
    sale=db.get(m.Sale,sale_id)
    if not sale: raise HTTPException(404,"Sale not found")
    items=db.scalars(select(m.SaleItem).where(m.SaleItem.sale_id==sale_id)).all()
    return {"invoice_no":sale.invoice_no,"date_utc":sale.created_at,"customer_id":sale.customer_id,
            "employee_id":sale.employee_id,"currency":sale.currency,"items":items,"subtotal":sale.subtotal,
            "discount":sale.discount,"total":sale.total,"paid":sale.paid,"balance":sale.balance,"note":sale.note}

@app.get("/sales")
def sales(db:Session=Depends(get_db), user=Depends(require_roles("owner","manager"))):
    return db.scalars(select(m.Sale).order_by(m.Sale.created_at.desc())).all()

@app.get("/sales/{sale_id}/receipt")
def get_receipt(sale_id:int,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager","employee"))):
    return receipt_data(sale_id,db)

@app.post("/sales/{sale_id}/payments")
def add_payment(sale_id:int,data:s.PaymentIn,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager","employee"))):
    sale=db.get(m.Sale,sale_id)
    if not sale: raise HTTPException(404,"Sale not found")
    if data.amount>sale.balance: raise HTTPException(400,"Payment exceeds outstanding balance")
    db.add(m.Payment(sale_id=sale_id,amount=data.amount,currency=sale.currency,method=data.method,note=data.note))
    sale.paid=round(sale.paid+data.amount,2); sale.balance=round(sale.total-sale.paid,2)
    db.commit(); return {"invoice_no":sale.invoice_no,"currency":sale.currency,"paid":sale.paid,"remaining_balance":sale.balance}

@app.get("/customers/{customer_id}/balance")
def customer_balance(customer_id:int,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager","employee"))):
    if not db.get(m.Customer,customer_id): raise HTTPException(404,"Customer not found")
    result={"customer_id":customer_id,"AFN":0.0,"USD":0.0}
    for sale in db.scalars(select(m.Sale).where(m.Sale.customer_id==customer_id)).all():
        result[sale.currency]=round(result[sale.currency]+sale.balance,2)
    return result

@app.post("/expenses")
def add_expense(data:s.ExpenseIn,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager"))):
    currency_ok(data.currency); obj=m.Expense(**data.model_dump()); db.add(obj); db.commit(); db.refresh(obj); return obj

@app.get("/expenses")
def expenses(db:Session=Depends(get_db),user=Depends(require_roles("owner","manager"))):
    return db.scalars(select(m.Expense).order_by(m.Expense.created_at.desc())).all()

@app.put("/settings/exchange-rate")
def set_rate(data:s.RateIn,db:Session=Depends(get_db),user=Depends(require_roles("owner"))):
    setting=db.get(m.Setting,"afn_per_usd")
    if setting: setting.value=str(data.afn_per_usd)
    else: db.add(m.Setting(key="afn_per_usd",value=str(data.afn_per_usd)))
    db.commit(); return {"afn_per_usd":data.afn_per_usd}

@app.get("/settings/exchange-rate")
def get_rate(db:Session=Depends(get_db),user=Depends(require_roles("owner","manager"))):
    setting=db.get(m.Setting,"afn_per_usd")
    return {"afn_per_usd":float(setting.value) if setting else None}

@app.get("/reports/daily")
def daily_report(report_date:date|None=None,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager"))):
    day=report_date or date.today()
    start=datetime.combine(day,time.min); end=start+timedelta(days=1)
    sales=db.scalars(select(m.Sale).where(m.Sale.created_at>=start,m.Sale.created_at<end)).all()
    expenses=db.scalars(select(m.Expense).where(m.Expense.created_at>=start,m.Expense.created_at<end)).all()
    report={c:{"invoice_total":0.0,"cash_collected":0.0,"customer_debt_added":0.0,"expenses":0.0,"gross_profit":0.0}
            for c in ("AFN","USD")}
    for x in sales:
        r=report[x.currency]; r["invoice_total"]+=x.total; r["cash_collected"]+=x.paid
        r["customer_debt_added"]+=x.balance; r["gross_profit"]+=x.total-x.cost_total-x.discount
    for x in expenses: report[x.currency]["expenses"]+=x.amount
    for r in report.values():
        for k in r: r[k]=round(r[k],2)
    return {"date":str(day),"timezone_note":"Server date/time; configure server timezone for local business-day reporting.","by_currency":report}

@app.get("/reports/profit-loss")
def profit_loss(start_date:date,end_date:date,db:Session=Depends(get_db),user=Depends(require_roles("owner","manager"))):
    if end_date<start_date: raise HTTPException(400,"end_date must not be earlier than start_date")
    start=datetime.combine(start_date,time.min); end=datetime.combine(end_date+timedelta(days=1),time.min)
    sales=db.scalars(select(m.Sale).where(m.Sale.created_at>=start,m.Sale.created_at<end)).all()
    expenses=db.scalars(select(m.Expense).where(m.Expense.created_at>=start,m.Expense.created_at<end)).all()
    result={c:{"net_sales":0.0,"cost_of_goods_sold":0.0,"gross_profit":0.0,"operating_expenses":0.0,"estimated_net_profit":0.0}
            for c in ("AFN","USD")}
    for x in sales:
        r=result[x.currency]; r["net_sales"]+=x.total; r["cost_of_goods_sold"]+=x.cost_total
    for x in expenses: result[x.currency]["operating_expenses"]+=x.amount
    for r in result.values():
        r["gross_profit"]=r["net_sales"]-r["cost_of_goods_sold"]
        r["estimated_net_profit"]=r["gross_profit"]-r["operating_expenses"]
        for k in r: r[k]=round(r[k],2)
    return {"start_date":str(start_date),"end_date":str(end_date),"by_currency":result,
            "caveat":"Estimated report; excludes taxes, returns, depreciation and unrecorded costs."}
