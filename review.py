"""The review inbox. Every posted bank transaction waits here until the user files it as an expense,
income, money paid back toward an earlier expense, or ignores it. Suggestions come from the user's
last decision for the same merchant first, then from how they've filed that Plaid category before,
then from Plaid's own category."""
import datetime
import re

from flask import flash, redirect, render_template, request, url_for

from app import (
    app, expense_tracker as db, Account, BankTransaction, Expense, ExpenseCategory, ExpensePlace,
    ExpenseSubCategory, Income, IncomeSource, PlaidAccount, PlaidCategoryMap, Reimbursement, ReviewRule,
    budget_spending, money, set_tags,
)

# Card payments and transfers between your own accounts: money moving, not spent or earned. Other
# loan payments (student loan, car, personal) are spending against the budget - see _is_money_movement.
MONEY_MOVEMENT_CATEGORIES = {'TRANSFER_IN', 'TRANSFER_OUT', 'LOAN_PAYMENTS'}
TRUSTED_CONFIDENCE = {'VERY_HIGH', 'HIGH'}
PAYBACK_LOOKBACK_DAYS = 365
RECENTLY_REVIEWED_LIMIT = 30
CENT = 0.005

# Where a Plaid category lands among the user's own categories when they haven't filed one like it
# before (after that, their own choice is remembered). Keywords are matched against Plaid's detailed
# category, which starts with its primary one, so this works across versions of Plaid's category
# list. First match wins; if the category it points to doesn't exist (renamed or deleted), the line
# is left for the user to pick rather than inventing a new category. The subcategory is only used
# if the user has it under that category.
PLAID_CATEGORY_HOMES = [
    ('STUDENT_LOAN', 'Debt', 'Student Loans'),
    ('CAR_PAYMENT', 'Debt', 'Car Loan'),
    ('PERSONAL_LOAN', 'Debt', 'Personal Loan'),
    ('MORTGAGE', 'Debt', 'Mortgage'),
    ('LOAN_PAYMENTS', 'Debt', None),
    ('AUTOMOTIVE', 'Transport', 'Car Maintenance'),
    ('INSURANCE', 'Living', 'Insurance'),
    ('GROCER', 'Food', 'Groceries'),
    ('COFFEE', 'Food', 'Coffee'),
    ('BEER', 'Food', 'Bars'),
    ('LIQUOR', 'Food', 'Bars'),
    ('RESTAURANT', 'Food', 'Restaurants'),
    ('FAST_FOOD', 'Food', 'Restaurants'),
    ('FOOD', 'Food', None),
    ('GAS_AND_ELECTRIC', 'Living', 'Utilities'),
    ('TAXI', 'Transport', 'Rideshare'),
    ('RIDE_SHARE', 'Transport', 'Rideshare'),
    ('PARKING', 'Transport', 'Parking'),
    ('PUBLIC_TRANSIT', 'Transport', 'Public Transit'),
    ('TRANSPORTATION_GAS', 'Transport', 'Gas'),
    ('FUEL', 'Transport', 'Gas'),
    ('TRANSPORT', 'Transport', None),
    ('INTERNET', 'Living', 'Internet'),
    ('CABLE', 'Living', 'Internet'),
    ('TELEPHONE', 'Living', 'Phone'),
    ('UTILITIES_RENT', 'Living', 'Rent'),
    ('RENT_AND_UTILITIES', 'Living', 'Utilities'),
    ('HOME_IMPROVEMENT', 'Living', 'Household'),
    ('GENERAL_SERVICES', 'Living', None),
    ('BANK_FEES', 'Living', None),
    ('GYM', 'Health', 'Gym'),
    ('FITNESS', 'Health', 'Gym'),
    ('PHARMAC', 'Health', 'Pharmacy'),
    ('PERSONAL_CARE', 'Health', 'Personal Care'),
    ('MEDICAL', 'Health', 'Medical'),
    ('HEALTH', 'Health', 'Medical'),
    ('CLOTHING', 'Shopping', 'Clothes'),
    ('ELECTRONICS', 'Shopping', 'Electronics'),
    ('GIFT', 'Shopping', 'Gifts'),
    ('MERCHANDISE', 'Shopping', None),
    ('FLIGHT', 'Travel', 'Flights'),
    ('LODGING', 'Travel', 'Lodging'),
    ('TRAVEL', 'Travel', None),
    ('ENTERTAINMENT', 'Fun', 'Entertainment'),
]


class ReviewError(Exception):
    pass


@app.context_processor
def inject_review_count():
    return {'review_count': BankTransaction.query.filter_by(status='new').count()}


@app.route('/review')
def review():
    context = _suggestion_context()
    account_names = _account_names()
    rows = []
    budget_months = {}
    for line in BankTransaction.query.filter_by(status='new').order_by(BankTransaction.date.desc(), BankTransaction.id.desc()):
        suggestion = _suggest(line, context)
        rows.append({
            'line': line,
            'suggestion': suggestion,
            'account': account_names.get(line.plaid_account_id, 'Untracked account'),
            'ready': _ready(suggestion),
            'month': line.date.strftime('%Y-%m'),
        })
        if line.amount > 0 and rows[-1]['month'] not in budget_months:
            budget_months[rows[-1]['month']] = budget_spending(datetime.datetime(line.date.year, line.date.month, 1))

    recent = (BankTransaction.query.filter(BankTransaction.status != 'new', BankTransaction.reviewed_at.isnot(None))
              .order_by(BankTransaction.reviewed_at.desc()).limit(RECENTLY_REVIEWED_LIMIT).all())

    subcategories_by_category = context['categories']

    return render_template(
        'review.html',
        active_page='review',
        rows=rows,
        ready_count=sum(1 for r in rows if r['ready']),
        recent=[{'line': line, 'outcome': _describe_outcome(line), 'account': account_names.get(line.plaid_account_id, '')}
                for line in recent],
        category_names=sorted(subcategories_by_category),
        budget_months=budget_months,
        subcategories_by_category=subcategories_by_category,
        place_names=[p.name for p in ExpensePlace.query.order_by(ExpensePlace.name)],
        source_names=[s.name for s in IncomeSource.query.order_by(IncomeSource.name)],
        expense_choices=[{'id': e.id, 'label': _expense_label(e)} for e in context['payback_candidates']],
    )


@app.route('/review/<int:line_id>', methods=['POST'])
def review_file(line_id):
    line = BankTransaction.query.get_or_404(line_id)
    if line.status != 'new':
        flash('That transaction was already filed.')
        return redirect(url_for('review'))
    form = request.form
    try:
        action = form.get('action')
        if action == 'expense':
            _file_expense(line, form.get('category'), form.get('sub_category'), form.get('place'), form.get('tags'))
        elif action == 'income':
            _file_income(line, form.get('income_source'))
        elif action == 'payback':
            _file_payback(line, form.get('expense_id', type=int))
        elif action == 'ignore':
            _file_ignore(line)
        else:
            raise ReviewError('Pick what this transaction is.')
    except ReviewError as exc:
        db.session.rollback()
        flash(f'{line.merchant_name or line.description}: {exc}')
        return redirect(url_for('review'))
    db.session.commit()
    if action == 'expense' and form.get('then_split') and line.expense_id:
        return redirect(url_for('split_expense', expense_id=line.expense_id, next=url_for('review')))
    return redirect(url_for('review'))


@app.route('/review/approve', methods=['POST'])
def review_approve_all():
    """File every line whose suggestion is complete and trusted; leave the rest for the user."""
    context = _suggestion_context()
    filed = 0
    for line in BankTransaction.query.filter_by(status='new').order_by(BankTransaction.date, BankTransaction.id):
        suggestion = _suggest(line, context)
        if not _ready(suggestion):
            continue
        try:
            if suggestion['action'] == 'expense':
                _file_expense(line, suggestion['category'], suggestion['sub_category'], suggestion['place'])
            elif suggestion['action'] == 'income':
                _file_income(line, suggestion['income_source'])
            else:
                _file_ignore(line)
        except ReviewError:
            continue  # validation runs before any write, so the line is simply left for the user
        filed += 1
    db.session.commit()
    left = BankTransaction.query.filter_by(status='new').count()
    flash(f'Filed {filed} transaction(s) as suggested.' + (f' {left} still need a look.' if left else ''))
    return redirect(url_for('review'))


@app.route('/review/<int:line_id>/undo', methods=['POST'])
def review_undo(line_id):
    """Put a reviewed line back in the inbox, removing whatever it was filed as."""
    line = BankTransaction.query.get_or_404(line_id)
    if line.status == 'new':
        return redirect(url_for('review'))
    if line.expense_id:
        expense = db.session.get(Expense, line.expense_id)
        parts = expense.split_group if expense else []
        if any(Reimbursement.query.filter_by(expense_id=p.id).first() for p in parts):
            flash('Money has been paid back toward that expense - undo those paybacks first.')
            return redirect(url_for('review'))
        for part in reversed(parts):  # a split purchase goes back as one line
            db.session.delete(part)
    if line.income_id:
        income = db.session.get(Income, line.income_id)
        if income:
            db.session.delete(income)
    if line.reimbursement_id:
        payback = db.session.get(Reimbursement, line.reimbursement_id)
        if payback:
            expense = db.session.get(Expense, payback.expense_id)
            if expense:
                expense.reimbursed = max((expense.reimbursed or 0.0) - payback.amount, 0.0)
            db.session.delete(payback)
    line.status = 'new'
    line.expense_id = line.income_id = line.reimbursement_id = None
    line.reviewed_at = None
    db.session.commit()
    flash(f'Moved "{line.merchant_name or line.description}" back to To Review.')
    return redirect(url_for('review'))


def _suggestion_context():
    since = datetime.datetime.utcnow() - datetime.timedelta(days=PAYBACK_LOOKBACK_DAYS)
    candidates = [
        e for e in Expense.query.filter(Expense.date >= since).order_by(Expense.date.desc(), Expense.id.desc())
        if e.net_amount > CENT
    ]
    categories = ExpenseCategory.query.order_by(ExpenseCategory.name).all()
    subcategories = {c.name: [] for c in categories}
    names_by_id = {c.id: c.name for c in categories}
    for sub in ExpenseSubCategory.query.order_by(ExpenseSubCategory.name):
        if sub.category_id in names_by_id:
            subcategories[names_by_id[sub.category_id]].append(sub.name)
    return {
        'categories': subcategories,
        'rules': {r.key: r for r in ReviewRule.query.all()},
        'category_map': {m.pfc_detailed: (m.category, m.sub_category) for m in PlaidCategoryMap.query.all()},
        'payback_candidates': candidates,
    }


def _suggest(line, context):
    """What this line most likely is. `basis` says why: 'rule' (the user's past choice), 'plaid'
    (Plaid was confident), or 'unsure' (Plaid's low-confidence guess - never auto-approved)."""
    money_out = line.amount > 0
    suggestion = {'action': 'ignore', 'category': None, 'sub_category': None, 'place': line.merchant_name,
                  'income_source': None, 'expense_id': None, 'basis': 'plaid'}

    rule = context['rules'].get(_rule_key(line))
    if rule:
        suggestion.update(action=rule.action, category=rule.category, sub_category=rule.sub_category,
                          place=rule.place or line.merchant_name, income_source=rule.income_source, basis='rule')
        return suggestion

    confident = line.pfc_confidence in TRUSTED_CONFIDENCE
    if _is_money_movement(line):
        suggestion['basis'] = 'plaid' if confident else 'unsure'
    elif money_out:
        category, sub_category = _category_for(line, context['category_map'], context['categories'])
        suggestion.update(action='expense', category=category, sub_category=sub_category,
                          basis='plaid' if confident and category else 'unsure')
    elif line.pfc_primary == 'INCOME':
        suggestion['action'] = 'income'
    else:
        match = _matching_expense(line, context['payback_candidates'])
        if match:
            suggestion.update(action='payback', expense_id=match.id)
        else:
            suggestion['basis'] = 'unsure'
    return suggestion


def _is_money_movement(line):
    """Transfers and credit card payments only move money around (the card's purchases are already
    expenses). A payment on any other loan is a real monthly cost, so it's filed as an expense."""
    if line.pfc_primary not in MONEY_MOVEMENT_CATEGORIES:
        return False
    if line.pfc_primary == 'LOAN_PAYMENTS' and line.amount > 0:
        return 'CREDIT_CARD' in (line.pfc_detailed or '').upper()
    return True


def _ready(suggestion):
    """Whether Approve All can file this line without the user looking at it."""
    if suggestion['basis'] == 'unsure':
        return False
    if suggestion['action'] == 'expense':
        return bool(suggestion['category'])
    if suggestion['action'] == 'income':
        return bool(suggestion['income_source'])
    return suggestion['action'] == 'ignore'


def _rule_key(line):
    """Merchant identity for remembered decisions: digits and punctuation dropped (store numbers,
    dates, reference ids vary between charges), and money in/out kept apart (a store's refund
    shouldn't be suggested as a purchase)."""
    words = re.sub(r'[^A-Z]+', ' ', (line.merchant_name or line.description or '').upper()).split()
    if not words:
        return None
    return f"{'out' if line.amount > 0 else 'in'}:{' '.join(words)}"[:160]


def _category_for(line, category_map, categories):
    """One of the user's categories for this line, or (None, None) to leave it for them to pick."""
    learned = category_map.get(line.pfc_detailed)
    if learned and learned[0] in categories:
        return learned
    plaid_category = (line.pfc_detailed or line.pfc_primary or '').upper()
    if not plaid_category:
        return None, None
    by_lower_name = {name.lower(): name for name in categories}
    for keyword, home, sub_category in PLAID_CATEGORY_HOMES:
        if keyword in plaid_category:
            name = by_lower_name.get(home.lower())
            if name is None:
                return None, None
            return name, sub_category if sub_category in categories[name] else 'Misc'
    return None, None


def _matching_expense(line, candidates):
    """Most recent earlier expense at the same place with enough left to cover this refund."""
    merchant = (line.merchant_name or '').lower()
    if not merchant:
        return None
    refund = -line.amount
    for expense in candidates:
        if expense.date <= line.date and (expense.place or '').lower() == merchant and expense.net_amount + CENT >= refund:
            return expense
    return None


def _file_expense(line, category, sub_category, place, tags=None):
    if line.amount <= 0:
        raise ReviewError("money coming in can't be an expense - file it as income or as a payback.")
    category = (category or '').strip()[:50]
    if not category:
        raise ReviewError('pick a category.')
    sub_category = (sub_category or '').strip()[:50] or 'Misc'
    place = (place or '').strip()[:100] or None

    category_row = ExpenseCategory.query.filter_by(name=category).first()
    if category_row is None:
        # Only the user's own categories, so a typo or a stale suggestion can't start a new one
        # that no budget covers. New ones are added deliberately, with the + button.
        raise ReviewError(f'"{category}" isn\'t one of your categories - pick one from the list.')
    if sub_category != 'Misc' and not ExpenseSubCategory.query.filter_by(category_id=category_row.id, name=sub_category).first():
        db.session.add(ExpenseSubCategory(category_id=category_row.id, name=sub_category))
    if place and not ExpensePlace.query.filter_by(name=place).first():
        db.session.add(ExpensePlace(name=place))

    expense = Expense(amount=line.amount, category=category, sub_category=sub_category, place=place,
                      description=line.description, date=line.date)
    db.session.add(expense)
    set_tags(expense, tags)
    db.session.flush()
    _mark_reviewed(line, 'expense', expense_id=expense.id)
    _remember(line, action='expense', category=category, sub_category=sub_category, place=place)
    if line.pfc_detailed:
        mapping = PlaidCategoryMap.query.filter_by(pfc_detailed=line.pfc_detailed).first()
        if mapping is None:
            mapping = PlaidCategoryMap(pfc_detailed=line.pfc_detailed)
            db.session.add(mapping)
        mapping.category, mapping.sub_category = category, sub_category


def _file_income(line, source):
    if line.amount >= 0:
        raise ReviewError("money going out can't be income.")
    source = (source or '').strip()[:50]
    if not source:
        raise ReviewError('pick an income source.')

    if not IncomeSource.query.filter_by(name=source).first():
        db.session.add(IncomeSource(name=source))
    income = Income(amount=-line.amount, source=source, description=line.description, date=line.date)
    db.session.add(income)
    db.session.flush()
    _mark_reviewed(line, 'income', income_id=income.id)
    _remember(line, action='income', income_source=source)


def _file_payback(line, expense_id):
    if line.amount >= 0:
        raise ReviewError('only money coming in can pay back an expense.')
    expense = db.session.get(Expense, expense_id) if expense_id else None
    if expense is None:
        raise ReviewError('pick the expense this pays back.')
    amount = -line.amount
    if amount > expense.net_amount + CENT:
        raise ReviewError(f'${amount:,.2f} is more than the ${expense.net_amount:,.2f} still unpaid on that expense - '
                          'pick another expense or file it as income.')
    payback = Reimbursement(expense_id=expense.id, amount=amount, date=line.date, description=line.description)
    db.session.add(payback)
    db.session.flush()
    expense.reimbursed = (expense.reimbursed or 0.0) + amount
    _mark_reviewed(line, 'payback', reimbursement_id=payback.id)


def _file_ignore(line):
    _mark_reviewed(line, 'ignored')
    _remember(line, action='ignore')


def _mark_reviewed(line, status, expense_id=None, income_id=None, reimbursement_id=None):
    line.status = status
    line.expense_id, line.income_id, line.reimbursement_id = expense_id, income_id, reimbursement_id
    line.reviewed_at = datetime.datetime.utcnow()


def _remember(line, action, category=None, sub_category=None, place=None, income_source=None):
    """The latest decision for a merchant wins. Paybacks aren't remembered - each one belongs to a
    specific expense."""
    key = _rule_key(line)
    if key is None:
        return
    rule = ReviewRule.query.filter_by(key=key).first()
    if rule is None:
        rule = ReviewRule(key=key)
        db.session.add(rule)
    rule.action = action
    rule.category, rule.sub_category, rule.place = category, sub_category, place
    rule.income_source = income_source


def _account_names():
    names = {a.id: a.name for a in Account.query.all()}
    return {pa.plaid_account_id: names.get(pa.account_id, 'Untracked account') for pa in PlaidAccount.query.all()}


def _expense_label(expense):
    category = expense.category + (f' › {expense.sub_category}' if expense.sub_category and expense.sub_category != 'Misc' else '')
    where = expense.place or expense.description or ''
    unpaid = f'${expense.net_amount:,.2f}' + (f' of ${expense.amount:,.2f}' if expense.reimbursed else '')
    return f'{expense.date:%b %d, %Y} · {category}{f" · {where}" if where else ""} · {unpaid} unpaid'


def _describe_outcome(line):
    if line.status == 'expense':
        expense = db.session.get(Expense, line.expense_id) if line.expense_id else None
        if not expense:
            return 'Expense (since deleted)'
        group = expense.split_group
        if len(group) > 1:
            return 'Expense · split: ' + ', '.join(f'{p.category} {money(p.amount)}' for p in group)
        return f'Expense · {expense.category} › {expense.sub_category}'
    if line.status == 'income':
        income = db.session.get(Income, line.income_id) if line.income_id else None
        if not income:
            return 'Income (since deleted)'
        return f'Income · {income.source}'
    if line.status == 'payback':
        payback = db.session.get(Reimbursement, line.reimbursement_id) if line.reimbursement_id else None
        expense = db.session.get(Expense, payback.expense_id) if payback else None
        if not expense:
            return 'Payback'
        return f'Paid back toward {expense.place or expense.category} ({expense.date:%b %d, %Y})'
    return 'Ignored'
