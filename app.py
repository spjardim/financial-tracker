import os
import calendar
import csv
import datetime
import io
import math
from urllib.parse import urlparse
from dotenv import load_dotenv
from flask import Flask, Response, render_template, request, url_for, redirect, flash, jsonify
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, text


basedir = os.path.abspath(os.path.dirname(__file__))
# Local dev only: .env is excluded from the Docker image, so in production the
# variables come from the container's environment instead.
load_dotenv(os.path.join(basedir, '.env'))

db_path = os.environ.get('DATABASE_PATH', os.path.join(basedir, 'database.db'))
os.makedirs(os.path.dirname(db_path), exist_ok=True)

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret-key')

expense_tracker = SQLAlchemy(app)


@app.template_filter('money')
def money(value, decimals=2):
    """$1,234.50 / -$1,234.50 (Python's own format would put the sign after the $)."""
    sign = '-' if value < 0 else ''
    return f'{sign}${abs(value):,.{decimals}f}'



# Many tags per expense, many expenses per tag.
expense_tag = expense_tracker.Table(
    'expense_tag',
    expense_tracker.Column('expense_id', expense_tracker.Integer, expense_tracker.ForeignKey('expense.id'), primary_key=True),
    expense_tracker.Column('tag_id', expense_tracker.Integer, expense_tracker.ForeignKey('tag.id'), primary_key=True),
)


class Tag(expense_tracker.Model):
    """A label that cuts across categories - "Miami trip", "Tax deductible" - so the total of
    everything under it can be seen regardless of which categories it was filed in."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    name = expense_tracker.Column(expense_tracker.String(50), unique=True, nullable=False)


class Expense(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    amount = expense_tracker.Column(expense_tracker.Float, nullable=False)
    category = expense_tracker.Column(expense_tracker.String(50), nullable=False)
    sub_category = expense_tracker.Column(expense_tracker.String(50))
    place = expense_tracker.Column(expense_tracker.String(100))
    description = expense_tracker.Column(expense_tracker.String(200))
    date = expense_tracker.Column(expense_tracker.DateTime, default=datetime.datetime.utcnow)
    # Total of the Reimbursements linked to this expense. Reports use net_amount, so a friend's
    # January Venmo for a December dinner lowers December rather than showing up in January.
    reimbursed = expense_tracker.Column(expense_tracker.Float, nullable=False, default=0.0)
    tags = expense_tracker.relationship('Tag', secondary=expense_tag, order_by='Tag.name', lazy='selectin',
                                        backref=expense_tracker.backref('expenses', lazy='dynamic'))
    # A purchase split across categories is one expense per part: the first part (the one a bank
    # line points at) holds the rest as split_parts, so every total counts each part in its own
    # category with nothing special-cased.
    split_of_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('expense.id'))
    split_parts = expense_tracker.relationship(
        'Expense', order_by='Expense.id', lazy='selectin',
        backref=expense_tracker.backref('split_parent', remote_side='Expense.id'))

    @property
    def split_group(self):
        """Every part of the purchase this expense belongs to, first part first ([self] if unsplit)."""
        first = self.split_parent or self
        return [first] + list(first.split_parts)

    @property
    def net_amount(self):
        return self.amount - (self.reimbursed or 0.0)

    def __repr__(self):
        return f'<Expense {self.id} - {self.amount} - {self.category}>'


class Income(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    amount = expense_tracker.Column(expense_tracker.Float, nullable=False)
    source = expense_tracker.Column(expense_tracker.String(50), nullable=False)
    description = expense_tracker.Column(expense_tracker.String(200))
    date = expense_tracker.Column(expense_tracker.DateTime, default=datetime.datetime.utcnow)

    def __repr__(self):
        return f'<Income {self.id} - {self.amount} - {self.source}>'


class IncomeSource(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    name = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)

    def __repr__(self):
        return f'<IncomeSource {self.name}>'


class ExpenseCategory(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    name = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)

    def __repr__(self):
        return f'<ExpenseCategory {self.name}>'

class ExpenseSubCategory(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    category_id = expense_tracker.Column(
        expense_tracker.Integer, expense_tracker.ForeignKey('expense_category.id'), nullable=False
    )
    name = expense_tracker.Column(expense_tracker.String(100), nullable=False)

    __table_args__ = (
        expense_tracker.UniqueConstraint('category_id', 'name', name='uq_subcategory_per_category'),
    )

    def __repr__(self):
        return f'<ExpenseSubCategory {self.name}>'


class ExpensePlace(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    name = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)

    def __repr__(self):
        return f'<ExpensePlace {self.name}>'


class CategoryBudget(expense_tracker.Model):
    """A category's budget from `month` onward, until a later row changes it - so raising the food
    budget in June doesn't rewrite what January was measured against. An amount of None ends the
    budget from that month on. A 'year' budget covers bills that don't land every month (insurance,
    annual subscriptions): spending is measured from January 1 against the yearly amount."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    category_id = expense_tracker.Column(
        expense_tracker.Integer, expense_tracker.ForeignKey('expense_category.id'), nullable=False
    )
    month = expense_tracker.Column(expense_tracker.DateTime, nullable=False)  # first of the month
    amount = expense_tracker.Column(expense_tracker.Float)
    period = expense_tracker.Column(expense_tracker.String(5), nullable=False, default='month')

    __table_args__ = (
        expense_tracker.UniqueConstraint('category_id', 'month', name='uq_budget_per_category_month'),
    )


BUDGET_PERIODS = ['month', 'year']

# What a brand-new database starts with - few enough top-level categories that every one gets its
# own slice in the breakdown charts. Bank transactions are matched to these by Plaid category
# (review.PLAID_CATEGORY_HOMES), so renaming one here should be mirrored there.
DEFAULT_EXPENSE_CATEGORIES = {
    'Living': ['Rent', 'Utilities', 'Internet', 'Phone', 'Insurance', 'Household'],
    'Food': ['Groceries', 'Restaurants', 'Coffee', 'Bars'],
    'Transport': ['Gas', 'Rideshare', 'Parking', 'Public Transit', 'Car Maintenance'],
    'Shopping': ['Clothes', 'Electronics', 'Gifts'],
    'Health': ['Medical', 'Pharmacy', 'Gym', 'Personal Care'],
    'Fun': ['Entertainment', 'Hobbies', 'Subscriptions'],
    'Travel': ['Flights', 'Lodging'],
    'Debt': ['Student Loans', 'Car Loan', 'Personal Loan'],
}


ACCOUNT_TYPES = ['asset', 'investment', 'liability']
ACCOUNT_TYPE_LABELS = {'asset': 'Asset', 'investment': 'Investment', 'liability': 'Liability'}


class Account(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    name = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)
    account_type = expense_tracker.Column(expense_tracker.String(10), nullable=False)

    def __repr__(self):
        return f'<Account {self.name} - {self.account_type}>'


class AccountBalance(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    account_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('account.id'), nullable=False)
    # Always normalized to the first of the month - net worth is a month-end snapshot, not a
    # dated transaction, so there is at most one balance per account per month.
    date = expense_tracker.Column(expense_tracker.DateTime, nullable=False)
    balance = expense_tracker.Column(expense_tracker.Float, nullable=False)

    __table_args__ = (
        expense_tracker.UniqueConstraint('account_id', 'date', name='uq_balance_per_account_month'),
    )

    def __repr__(self):
        return f'<AccountBalance {self.account_id} - {self.date} - {self.balance}>'


class Reimbursement(expense_tracker.Model):
    """Money paid back toward an expense (a friend's share, a refund). Kept separately so the
    expense still shows what was charged while counting only what was actually spent."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    expense_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('expense.id'), nullable=False)
    amount = expense_tracker.Column(expense_tracker.Float, nullable=False)
    date = expense_tracker.Column(expense_tracker.DateTime, nullable=False)
    description = expense_tracker.Column(expense_tracker.String(200))


class PlaidItem(expense_tracker.Model):
    """One bank login linked through Plaid. Its access token lives in the environment
    (PLAID_ACCESS_TOKEN_<label>), never in the database."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    item_id = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)
    label = expense_tracker.Column(expense_tracker.String(100), nullable=False)
    institution_name = expense_tracker.Column(expense_tracker.String(100))
    transactions_cursor = expense_tracker.Column(expense_tracker.Text)
    transactions_status = expense_tracker.Column(expense_tracker.String(40))
    # Transactions dated before this aren't pulled in, so ones already entered by hand before
    # the bank was linked don't show up again. `flask plaid-backfill` moves it earlier.
    import_from = expense_tracker.Column(expense_tracker.DateTime, nullable=False)
    last_synced_at = expense_tracker.Column(expense_tracker.DateTime)
    last_error = expense_tracker.Column(expense_tracker.String(300))


class PlaidAccount(expense_tracker.Model):
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    plaid_account_id = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)
    item_id = expense_tracker.Column(expense_tracker.String(100), nullable=False)
    persistent_account_id = expense_tracker.Column(expense_tracker.String(100))
    mask = expense_tracker.Column(expense_tracker.String(10))
    plaid_type = expense_tracker.Column(expense_tracker.String(20))
    plaid_subtype = expense_tracker.Column(expense_tracker.String(40))
    # NULL once the user deletes the local account - remembered so the next sync
    # doesn't recreate an account they chose to stop tracking.
    account_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('account.id'))
    # Older than its item's last_synced_at means the bank stopped sharing (or closed) the account.
    last_seen_at = expense_tracker.Column(expense_tracker.DateTime)


class PlaidCategoryMap(expense_tracker.Model):
    """Which expense category the user files each Plaid category under - the fallback suggestion
    for merchants they haven't filed before. Renames and merges in the app keep it current."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    pfc_detailed = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)
    category = expense_tracker.Column(expense_tracker.String(50), nullable=False)
    sub_category = expense_tracker.Column(expense_tracker.String(50), nullable=False)


class BankTransaction(expense_tracker.Model):
    """A posted transaction pulled from a linked bank. It waits in the review inbox (status 'new')
    until the user files it as an expense, income or a reimbursement, or ignores it."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    plaid_transaction_id = expense_tracker.Column(expense_tracker.String(100), unique=True, nullable=False)
    item_id = expense_tracker.Column(expense_tracker.String(100), nullable=False)
    plaid_account_id = expense_tracker.Column(expense_tracker.String(100), nullable=False)
    date = expense_tracker.Column(expense_tracker.DateTime, nullable=False)
    # Plaid's sign convention: positive is money leaving the account, negative is money coming in.
    amount = expense_tracker.Column(expense_tracker.Float, nullable=False)
    merchant_name = expense_tracker.Column(expense_tracker.String(100))
    description = expense_tracker.Column(expense_tracker.String(200))
    pfc_primary = expense_tracker.Column(expense_tracker.String(60))
    pfc_detailed = expense_tracker.Column(expense_tracker.String(100))
    pfc_confidence = expense_tracker.Column(expense_tracker.String(20))
    status = expense_tracker.Column(expense_tracker.String(20), nullable=False, default='new')
    expense_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('expense.id'))
    income_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('income.id'))
    reimbursement_id = expense_tracker.Column(expense_tracker.Integer, expense_tracker.ForeignKey('reimbursement.id'))
    created_at = expense_tracker.Column(expense_tracker.DateTime, nullable=False, default=datetime.datetime.utcnow)
    reviewed_at = expense_tracker.Column(expense_tracker.DateTime)


class ReviewRule(expense_tracker.Model):
    """The user's last decision for a merchant (and money direction), suggested for its next transaction."""
    id = expense_tracker.Column(expense_tracker.Integer, primary_key=True)
    key = expense_tracker.Column(expense_tracker.String(160), unique=True, nullable=False)
    action = expense_tracker.Column(expense_tracker.String(20), nullable=False)
    category = expense_tracker.Column(expense_tracker.String(50))
    sub_category = expense_tracker.Column(expense_tracker.String(50))
    place = expense_tracker.Column(expense_tracker.String(100))
    income_source = expense_tracker.Column(expense_tracker.String(50))


def _drop_columns(table, columns):
    """Remove columns a table no longer uses (SQLite 3.35+). The income table once tracked tips,
    hours worked, shift and pay type - an existing database still has them, and the NOT NULL
    hours columns would reject new rows."""
    with expense_tracker.engine.connect() as conn:
        existing_columns = {row[1] for row in conn.execute(text(f'PRAGMA table_info({table})'))}
        for column in columns:
            if column in existing_columns:
                conn.execute(text(f'ALTER TABLE {table} DROP COLUMN {column}'))
        conn.commit()


def _migrate_expense_columns():
    """Backfill sub_category/place onto an expense table created before they existed."""
    with expense_tracker.engine.connect() as conn:
        existing_columns = {row[1] for row in conn.execute(text('PRAGMA table_info(expense)'))}
        if 'sub_category' not in existing_columns:
            conn.execute(text('ALTER TABLE expense ADD COLUMN sub_category VARCHAR(50)'))
        if 'place' not in existing_columns:
            conn.execute(text('ALTER TABLE expense ADD COLUMN place VARCHAR(100)'))
        if 'reimbursed' not in existing_columns:
            conn.execute(text('ALTER TABLE expense ADD COLUMN reimbursed FLOAT NOT NULL DEFAULT 0'))
        if 'split_of_id' not in existing_columns:
            conn.execute(text('ALTER TABLE expense ADD COLUMN split_of_id INTEGER REFERENCES expense(id)'))
        conn.commit()


def _migrate_plaid_account_columns():
    """Backfill last_seen_at onto a plaid_account table created before it existed, treating every
    account as seen at its bank's last sync so only later disappearances get flagged."""
    with expense_tracker.engine.connect() as conn:
        existing_columns = {row[1] for row in conn.execute(text('PRAGMA table_info(plaid_account)'))}
        if 'last_seen_at' not in existing_columns:
            conn.execute(text('ALTER TABLE plaid_account ADD COLUMN last_seen_at DATETIME'))
            conn.execute(text(
                'UPDATE plaid_account SET last_seen_at = '
                '(SELECT last_synced_at FROM plaid_item WHERE plaid_item.item_id = plaid_account.item_id)'
            ))
        conn.commit()


def _migrate_budget_columns():
    """Backfill period onto a category_budget table created before yearly budgets existed."""
    with expense_tracker.engine.connect() as conn:
        existing_columns = {row[1] for row in conn.execute(text('PRAGMA table_info(category_budget)'))}
        if 'period' not in existing_columns:
            conn.execute(text("ALTER TABLE category_budget ADD COLUMN period VARCHAR(5) NOT NULL DEFAULT 'month'"))
        conn.commit()


def _seed_lookup_tables():
    """Backfill the source/category lookup tables from existing rows the first time they run."""
    if IncomeSource.query.count() == 0:
        names = {i.source for i in Income.query.all()}
        names |= {'Johnny Macs Bartending', 'Grill Marx Bartending'}
        for name in sorted(names):
            expense_tracker.session.add(IncomeSource(name=name))
    if ExpenseCategory.query.count() == 0:
        names = {e.category for e in Expense.query.all()}
        if names:
            for name in sorted(names):
                expense_tracker.session.add(ExpenseCategory(name=name))
        else:
            for name, subcategories in DEFAULT_EXPENSE_CATEGORIES.items():
                category = ExpenseCategory(name=name)
                expense_tracker.session.add(category)
                expense_tracker.session.flush()
                for sub_name in subcategories:
                    expense_tracker.session.add(ExpenseSubCategory(category_id=category.id, name=sub_name))
    expense_tracker.session.commit()


with app.app_context():
    expense_tracker.create_all()
    _drop_columns('income', ['scheduled_hours', 'extra_hours', 'entry_type', 'shift'])
    _drop_columns('review_rule', ['income_type'])
    _migrate_expense_columns()
    _migrate_plaid_account_columns()
    _migrate_budget_columns()
    _seed_lookup_tables()

CHART_PLOT_HEIGHT = 212  # px, excludes the x-axis label band


def _nice_ceil(value):
    """Round up to a clean axis max (1/2/5/10 x a power of ten)."""
    if value <= 0:
        return 0
    magnitude = 10 ** math.floor(math.log10(value))
    residual = value / magnitude
    nice = 1 if residual <= 1 else 2 if residual <= 2 else 5 if residual <= 5 else 10
    return nice * magnitude


def _chart_from_series(labels, income_values, expense_values):
    """Shared bar-height/axis-tick math for both the monthly (per-month-of-a-year)
    and yearly (per-calendar-year) P&L charts - only the bucketing resolution differs."""
    axis_max = _nice_ceil(max(income_values + expense_values, default=0))

    def bar_height(value):
        return round(value / axis_max * CHART_PLOT_HEIGHT, 1) if axis_max else 0

    periods = [
        {
            'name': label,
            'income': income_values[i],
            'expenses': expense_values[i],
            'net': income_values[i] - expense_values[i],
            'income_height': bar_height(income_values[i]),
            'expense_height': bar_height(expense_values[i]),
        }
        for i, label in enumerate(labels)
    ]

    axis_ticks = [
        {
            'value': axis_max * fraction / 4,
            'bottom': round(CHART_PLOT_HEIGHT * fraction / 4, 1),
        }
        for fraction in range(4, -1, -1)
    ] if axis_max else [{'value': 0, 'bottom': 0}]

    return periods, axis_ticks


def _month_start(moment):
    return datetime.datetime(moment.year, moment.month, 1)


def _add_months(month_start, count):
    index = month_start.year * 12 + month_start.month - 1 + count
    return datetime.datetime(index // 12, index % 12 + 1, 1)


def _month_param(month_start):
    return month_start.strftime('%Y-%m')


def _build_yearly_chart(year, selected_month=None):
    """A column per month of `year`; each column links to that month's view."""
    year_start = datetime.datetime(year, 1, 1)
    next_year_start = datetime.datetime(year + 1, 1, 1)

    year_incomes = Income.query.filter(Income.date >= year_start, Income.date < next_year_start).all()
    year_expenses = Expense.query.filter(Expense.date >= year_start, Expense.date < next_year_start).all()

    monthly_income = [0.0] * 12
    monthly_expenses = [0.0] * 12
    for income in year_incomes:
        monthly_income[income.date.month - 1] += income.amount
    for expense in year_expenses:
        monthly_expenses[expense.date.month - 1] += expense.net_amount

    labels = [calendar.month_abbr[month] for month in range(1, 13)]
    periods, axis_ticks = _chart_from_series(labels, monthly_income, monthly_expenses)
    for month, period in enumerate(periods, start=1):
        month_start = datetime.datetime(year, month, 1)
        period['url'] = url_for('index', view='month', month=_month_param(month_start))
        period['selected'] = month_start == selected_month
    return periods, axis_ticks


def _build_all_years_chart():
    """One column per calendar year that has any data at all - the all-time view."""
    all_incomes = Income.query.all()
    all_expenses = Expense.query.all()

    years = sorted({i.date.year for i in all_incomes} | {e.date.year for e in all_expenses})
    if not years:
        years = [datetime.datetime.utcnow().year]

    year_index = {year: i for i, year in enumerate(years)}
    yearly_income = [0.0] * len(years)
    yearly_expenses = [0.0] * len(years)
    for income in all_incomes:
        yearly_income[year_index[income.date.year]] += income.amount
    for expense in all_expenses:
        yearly_expenses[year_index[expense.date.year]] += expense.net_amount

    labels = [str(year) for year in years]
    periods, axis_ticks = _chart_from_series(labels, yearly_income, yearly_expenses)
    for year, period in zip(years, periods):
        period['url'] = url_for('index', view='year', year=year)
        period['selected'] = False
    return periods, axis_ticks


def _parse_month(value):
    """'2026-03' (from <input type="month">) -> first of that month, or None if invalid."""
    try:
        year, month = (int(part) for part in (value or '').split('-'))
        return datetime.datetime(year, month, 1)
    except ValueError:
        return None


def _balance_history():
    """Every recorded month, newest first, with each account's balance - for the edit-history dialog."""
    accounts_by_id = {a.id: a for a in Account.query.all()}
    type_order = {t: i for i, t in enumerate(ACCOUNT_TYPES)}
    by_month = {}
    for b in AccountBalance.query.all():
        by_month.setdefault(b.date, []).append(b)

    history = []
    for month in sorted(by_month, reverse=True):
        entries = []
        net = 0.0
        for b in by_month[month]:
            account = accounts_by_id[b.account_id]
            net += -b.balance if account.account_type == 'liability' else b.balance
            entries.append({'account_id': account.id, 'name': account.name,
                            'account_type': account.account_type, 'balance': b.balance})
        entries.sort(key=lambda e: (type_order[e['account_type']], e['name']))
        history.append({'value': month.strftime('%Y-%m'), 'label': month.strftime('%B %Y'),
                        'net': net, 'entries': entries})
    return history


def _nice_floor(value):
    """Round down to a clean negative axis min - the mirror of _nice_ceil for the
    below-zero side, since net worth (unlike income/expenses) can go negative."""
    return -_nice_ceil(-value) if value < 0 else 0


def _build_net_worth_chart():
    """One point per month that has any recorded balance. Each account carries its most
    recent balance forward into later months: Plaid-synced accounts update on their own
    schedule while manual ones are entered at month-end, so a month where only some
    accounts have been recorded yet would otherwise show a false dip."""
    accounts_by_id = {a.id: a for a in Account.query.all()}
    balances = AccountBalance.query.order_by(AccountBalance.date).all()
    if not balances:
        return None

    balances_by_month = {}
    for b in balances:
        balances_by_month.setdefault(b.date, []).append(b)
    months = sorted(balances_by_month)
    latest_by_account = {}
    assets_by_month = []
    investments_by_month = []
    liabilities_by_month = []
    net_by_month = []
    for month in months:
        for b in balances_by_month[month]:
            latest_by_account[b.account_id] = b.balance

        def month_total(account_type):
            return sum(
                balance for account_id, balance in latest_by_account.items()
                if accounts_by_id[account_id].account_type == account_type
            )

        assets, investments, liabilities = month_total('asset'), month_total('investment'), month_total('liability')
        assets_by_month.append(assets)
        investments_by_month.append(investments)
        liabilities_by_month.append(liabilities)
        net_by_month.append(assets + investments - liabilities)

    axis_max = _nice_ceil(max(net_by_month + [0]))
    axis_min = _nice_floor(min(net_by_month + [0]))
    span = (axis_max - axis_min) or 1

    def y_for(value):
        return round((axis_max - value) / span * CHART_PLOT_HEIGHT, 1)

    point_count = len(months)
    points = [
        {
            'x': round((i / (point_count - 1) * 1000) if point_count > 1 else 500, 1),
            'y': y_for(value),
            'label': month.strftime('%b %Y'),
            'value': value,
        }
        for i, (month, value) in enumerate(zip(months, net_by_month))
    ]

    tick_count = 4
    axis_ticks = [
        {
            'value': axis_min + (axis_max - axis_min) * step / tick_count,
            'bottom': round((axis_min + (axis_max - axis_min) * step / tick_count - axis_min) / span * CHART_PLOT_HEIGHT, 1),
        }
        for step in range(tick_count, -1, -1)
    ]
    zero_bottom = round((0 - axis_min) / span * CHART_PLOT_HEIGHT, 1) if axis_min < 0 else None
    if zero_bottom is not None:
        axis_ticks = [t for t in axis_ticks if abs(t['bottom'] - zero_bottom) > 20]

    return {
        'points': points,
        'axis_ticks': axis_ticks,
        # Evenly spaced ticks don't land on $0 when the range spans negatives, so the
        # breakeven baseline is drawn separately at its true position.
        'zero_bottom': zero_bottom,
        'first_label': months[0].strftime('%b %Y'),
        'last_label': months[-1].strftime('%b %Y'),
        'current_assets': assets_by_month[-1],
        'current_investments': investments_by_month[-1],
        'has_investments': any(a.account_type == 'investment' for a in accounts_by_id.values()),
        'current_liabilities': liabilities_by_month[-1],
        'current_net_worth': net_by_month[-1],
        'prev_net_worth': net_by_month[-2] if point_count > 1 else None,
    }


def _category_totals(expenses):
    totals = {}
    for e in expenses:
        totals[e.category] = totals.get(e.category, 0.0) + e.net_amount
    return totals


def _source_totals(incomes):
    totals = {}
    for i in incomes:
        totals[i.source] = totals.get(i.source, 0.0) + i.amount
    return totals


def _place_totals(expenses):
    totals = {}
    for e in expenses:
        label = e.place or 'No Place'
        totals[label] = totals.get(label, 0.0) + e.net_amount
    return totals


def _subcategory_breakdowns(expenses):
    """Per-category subcategory totals for the drill-down pie. A category is only drillable
    if it has something besides the 'Misc' default - otherwise the drill-down is one slice."""
    totals_by_category = {}
    for e in expenses:
        subs = totals_by_category.setdefault(e.category, {})
        label = e.sub_category or 'Misc'
        subs[label] = subs.get(label, 0.0) + e.net_amount

    breakdowns = {}
    for category, subs in totals_by_category.items():
        rows, total = _breakdown_rows(subs)
        if any(r['label'] != 'Misc' for r in rows):
            breakdowns[category] = {'rows': rows, 'total': total}
    return breakdowns, sorted(breakdowns)


def _pct_change(current, previous):
    if not previous:
        return None
    return (current - previous) / previous * 100


CENT = 0.005
BUDGET_WARN_PCT = 90  # a budget this used up gets the warning color before it goes over


def _budget_timeline():
    """{category_id: [(month, amount, period), ...] oldest first} - every budget change ever made."""
    timeline = {}
    for b in CategoryBudget.query.order_by(CategoryBudget.month):
        timeline.setdefault(b.category_id, []).append((b.month, b.amount, b.period or 'month'))
    return timeline


def _budget_on(changes, month_start):
    """The budget in force for `month_start` - {'amount', 'period'} from the latest change made
    on or before it - or None."""
    current = None
    for month, amount, period in changes:
        if month > month_start:
            break
        current = (amount, period)
    if current is None or not current[0] or current[0] <= 0:
        return None
    return {'amount': current[0], 'period': current[1]}


def _months_with_data(first_month, last_month):
    """How many months from the first expense ever recorded through `last_month` - so a
    3-month average right after a fresh start isn't dragged down by months with no data."""
    earliest = expense_tracker.session.query(func.min(Expense.date)).scalar()
    if earliest is None:
        return 0
    first_month = max(first_month, _month_start(earliest))
    if first_month > last_month:
        return 0
    return (last_month.year - first_month.year) * 12 + last_month.month - first_month.month + 1


def _meter(amount, budget):
    pct = amount / budget * 100
    if amount > budget + CENT:
        status = 'over'
    elif pct >= BUDGET_WARN_PCT and budget - amount > CENT:
        status = 'warn'
    else:
        status = 'ok'
    return {'pct': pct, 'fill_pct': max(min(pct, 100), 0), 'status': status, 'left': budget - amount}


def budget_spending(month_start):
    """{category: {'spent', 'budget', 'period'}} for every budgeted category in a month, where
    spent is the month's spending for a monthly budget and January-to-date for a yearly one.
    Used by the review inbox to show where a transaction would leave its category."""
    year_start = datetime.datetime(month_start.year, 1, 1)
    month_end = _add_months(month_start, 1)
    timeline = _budget_timeline()
    month_spent, year_spent = {}, {}
    for e in Expense.query.filter(Expense.date >= year_start, Expense.date < month_end):
        year_spent[e.category] = year_spent.get(e.category, 0.0) + e.net_amount
        if e.date >= month_start:
            month_spent[e.category] = month_spent.get(e.category, 0.0) + e.net_amount
    result = {}
    for category in ExpenseCategory.query.all():
        budget = _budget_on(timeline.get(category.id, []), month_start)
        if budget:
            spent = (year_spent if budget['period'] == 'year' else month_spent).get(category.name, 0.0)
            result[category.name] = {'spent': spent, 'budget': budget['amount'], 'period': budget['period']}
    return result


def _budget_card(month_start, expenses, now):
    """Spent vs budget per category for one month, with last month and a 3-month average for
    context (also shown when setting budgets). Yearly budgets are measured January-to-date."""
    categories = ExpenseCategory.query.order_by(ExpenseCategory.name).all()
    timeline = _budget_timeline()
    spent = _category_totals(expenses)
    subcategory_spent = {}
    for e in expenses:
        subs = subcategory_spent.setdefault(e.category, {})
        label = e.sub_category or 'Misc'
        subs[label] = subs.get(label, 0.0) + e.net_amount

    year_start = datetime.datetime(month_start.year, 1, 1)
    year_spent = _category_totals(
        Expense.query.filter(Expense.date >= year_start, Expense.date < _add_months(month_start, 1)).all()
    )

    last_month_start = _add_months(month_start, -1)
    history_start = _add_months(month_start, -3)
    last_month_spent, history_spent = {}, {}
    for e in Expense.query.filter(Expense.date >= history_start, Expense.date < month_start):
        history_spent[e.category] = history_spent.get(e.category, 0.0) + e.net_amount
        if e.date >= last_month_start:
            last_month_spent[e.category] = last_month_spent.get(e.category, 0.0) + e.net_amount
    history_months = _months_with_data(history_start, last_month_start)

    is_current = month_start == _month_start(now)
    days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
    days_in_year = 366 if calendar.isleap(month_start.year) else 365
    month_pace = now.day / days_in_month * 100 if is_current else None
    year_pace = now.timetuple().tm_yday / days_in_year * 100 if is_current else None

    names = [(c.id, c.name) for c in categories]
    known = {c.name for c in categories}
    # An expense can still carry a category name that's no longer in the list.
    names += [(None, name) for name in sorted(spent) if name not in known]

    monthly, yearly, unbudgeted, editor = [], [], [], []
    for category_id, name in names:
        budget = _budget_on(timeline.get(category_id, []), month_start)
        amount = spent.get(name, 0.0)
        avg = history_spent.get(name, 0.0) / history_months if history_months else None
        if category_id is not None:
            editor.append({'id': category_id, 'name': name, 'avg': avg,
                           'budget': budget['amount'] if budget else None,
                           'period': budget['period'] if budget else 'month',
                           'last_month': last_month_spent.get(name, 0.0),
                           'year_spent': year_spent.get(name, 0.0)})
        if budget is None and abs(amount) < CENT:
            continue
        subs = sorted(subcategory_spent.get(name, {}).items(), key=lambda item: item[1], reverse=True)
        row = {
            'name': name,
            'spent': amount,
            'month_spent': amount,
            'last_month': last_month_spent.get(name, 0.0),
            'avg': avg,
            'subcategories': [{'name': n, 'spent': v} for n, v in subs if abs(v) >= CENT],
        }
        if budget is None:
            unbudgeted.append(row)
        elif budget['period'] == 'year':
            row.update(budget=budget['amount'], spent=year_spent.get(name, 0.0), pace_pct=year_pace)
            row.update(_meter(row['spent'], row['budget']))
            yearly.append(row)
        else:
            row.update(budget=budget['amount'], pace_pct=month_pace)
            row.update(_meter(amount, budget['amount']))
            monthly.append(row)

    for rows in (monthly, yearly):
        rows.sort(key=lambda r: (-r['budget'], r['name']))
    unbudgeted.sort(key=lambda r: -r['spent'])

    total_budget = sum(r['budget'] for r in monthly)
    total = {'budget': total_budget, 'spent': sum(r['spent'] for r in monthly), 'pace_pct': month_pace}
    per_day = None
    if total_budget:
        total.update(_meter(total['spent'], total_budget))
        if is_current and total['left'] > 0:
            per_day = total['left'] / (days_in_month - now.day + 1)

    return {
        'month_label': month_start.strftime('%B %Y'),
        'month_name': month_start.strftime('%B'),
        'month_value': _month_param(month_start),
        'year': month_start.year,
        'rows': monthly,
        'yearly': yearly,
        'unbudgeted': unbudgeted,
        'unbudgeted_spent': sum(r['spent'] for r in unbudgeted),
        'total': total,
        'per_day': per_day,
        'has_pace': is_current,
        'day': now.day if is_current else None,
        'days_in_month': days_in_month,
        'history_months': history_months,
        'editor': editor,
    }


def _financials_table(columns, index_of, expenses, incomes, now, budgets_for=None):
    """A statement with one column per period: income by source, spending by category, and what
    was left. `index_of(date)` gives a date's column (or None to skip it). `budgets_for(category)`,
    month columns only, gives each column's budget so overspending shows in the grid. Averages
    are always per month - over the months from the first entry to now (or the table's end)."""
    count = len(columns)
    by_category, by_subcategory, by_source = {}, {}, {}
    first = None
    for e in expenses:
        i = index_of(e.date)
        if i is None:
            continue
        first = min(first or e.date, e.date)
        by_category.setdefault(e.category, [0.0] * count)[i] += e.net_amount
        subs = by_subcategory.setdefault(e.category, {})
        subs.setdefault(e.sub_category or 'Misc', [0.0] * count)[i] += e.net_amount
    for income in incomes:
        i = index_of(income.date)
        if i is None:
            continue
        first = min(first or income.date, income.date)
        by_source.setdefault(income.source or 'Other', [0.0] * count)[i] += income.amount

    past = [i for i, c in enumerate(columns) if not c['future']]
    last_index = past[-1] if past else -1
    last_month = min(_month_start(now), columns[last_index]['last_month']) if past else None
    months_elapsed = 0
    if first is not None and last_month is not None and first <= last_month + datetime.timedelta(days=31):
        months_elapsed = max(0, (last_month.year - first.year) * 12 + last_month.month - first.month + 1)

    def avg(total):
        return total / months_elapsed if months_elapsed else None

    # Budgets over exactly the months Total and Avg/mo cover, each month at the budget it had then,
    # so Total vs Budget and Avg/mo vs Budget/mo stay like-for-like when a budget changes mid-year.
    # A yearly budget counts as a twelfth per month.
    window = [_add_months(_month_start(first), k) for k in range(months_elapsed)] if months_elapsed else []
    timeline = _budget_timeline()
    category_ids = {c.name: c.id for c in ExpenseCategory.query.all()}

    def budget_sum(name):
        changes = timeline.get(category_ids.get(name), [])
        amounts = [_budget_on(changes, m) for m in window]
        if not any(amounts):
            return None
        return sum(b['amount'] / 12 if b['period'] == 'year' else b['amount'] for b in amounts if b)

    shade = len(past) > 1  # shading against the busiest period needs more than one period

    def cells(values, budgets=None):
        peak = max(values, default=0) if shade else 0
        out = []
        running = 0.0
        for i, value in enumerate(values):
            running += value
            budget = budgets[i] if budgets else None
            cell = {
                'amount': value,
                'heat': round(value / peak, 3) if peak > 0 and value > 0 else 0,
                'future': columns[i]['future'],
                'over': False,
                'note': None,
            }
            if budget and budget['period'] == 'year':
                before = running - value
                cell['over'] = running > budget['amount'] + CENT and before <= budget['amount'] + CENT
                cell['note'] = f"{money(running, 0)} of {money(budget['amount'], 0)} yearly budget so far"
            elif budget:
                cell['over'] = value > budget['amount'] + CENT
                cell['note'] = f"of {money(budget['amount'], 0)} budget"
            out.append(cell)
        return out

    def plain(values):
        return [{'amount': v, 'future': columns[i]['future']} for i, v in enumerate(values)]

    rows = []
    for name, values in sorted(by_category.items(), key=lambda item: -sum(item[1])):
        budgets = budgets_for(name) if budgets_for else None
        total = sum(values)
        subrows = []
        subs = by_subcategory.get(name, {})
        if any(sub != 'Misc' for sub in subs):
            for sub_name, sub_values in sorted(subs.items(), key=lambda item: -sum(item[1])):
                sub_total = sum(sub_values)
                subrows.append({'name': sub_name, 'cells': cells(sub_values), 'total': sub_total, 'avg': avg(sub_total)})
        planned = budget_sum(name)
        rows.append({
            'name': name,
            'cells': cells(values, budgets),
            'total': total,
            'avg': avg(total),
            'budget_total': planned,
            'budget_avg': avg(planned) if planned is not None else None,
            'over': planned is not None and total > planned + CENT,
            'subrows': subrows,
        })

    spending = [sum(v[i] for v in by_category.values()) for i in range(count)]
    spending_total = sum(spending)
    income_rows = []
    for name, values in sorted(by_source.items(), key=lambda item: -sum(item[1])):
        total = sum(values)
        income_rows.append({'name': name, 'cells': plain(values), 'total': total, 'avg': avg(total)})
    income = [sum(v[i] for v in by_source.values()) for i in range(count)]
    income_total = sum(income)
    net = [income[i] - spending[i] for i in range(count)]
    net_total = income_total - spending_total
    planned_total = sum(r['budget_total'] for r in rows if r['budget_total'] is not None)
    has_budgets = any(r['budget_total'] is not None for r in rows)
    return {
        'columns': columns,
        'rows': rows,
        'totals': cells(spending),
        'grand_total': spending_total,
        'grand_avg': avg(spending_total),
        'income_rows': income_rows,
        'income_totals': plain(income),
        'income_total': income_total,
        'income_avg': avg(income_total),
        'net': plain(net),
        'net_total': net_total,
        'net_avg': avg(net_total),
        'rates': [{'amount': net[i] / income[i] * 100 if income[i] >= CENT else None,
                   'future': columns[i]['future']} for i in range(count)],
        'rate_total': net_total / income_total * 100 if income_total >= CENT else None,
        'any_over': any(c['over'] for r in rows for c in r['cells']) or any(r['over'] for r in rows),
        'has_budgets': has_budgets,
        'budget_total': planned_total,
        'budget_avg': avg(planned_total),
        'spending_over': has_budgets and spending_total > planned_total + CENT,
        # The plan: income minus budget is what the budget says you'd keep.
        'planned_net': income_total - planned_total,
        'planned_net_avg': avg(income_total - planned_total),
        'months_elapsed': months_elapsed,
    }


def _category_month_matrix(year, expenses, incomes, now):
    """One year, a column per month, with each month's budgets."""
    timeline = _budget_timeline()
    category_ids = {c.name: c.id for c in ExpenseCategory.query.all()}
    months = [datetime.datetime(year, m, 1) for m in range(1, 13)]
    current_month = _month_start(now)
    columns = [{'label': calendar.month_abbr[m.month], 'url': url_for('index', view='month', month=_month_param(m)),
                'future': m > current_month, 'last_month': m} for m in months]

    def budgets_for(name):
        changes = timeline.get(category_ids.get(name), [])
        return [_budget_on(changes, m) for m in months]

    table = _financials_table(columns, lambda d: d.month - 1 if d.year == year else None,
                              expenses, incomes, now, budgets_for)
    table.update(title='Financials by Month', column_noun='month')
    return table


def _category_year_matrix(expenses, incomes, now):
    """Every year side by side, for the all-time view."""
    years = {d.year for d in [e.date for e in expenses] + [i.date for i in incomes]}
    years = list(range(min(years | {now.year}), max(years | {now.year}) + 1))
    columns = [{'label': str(y), 'url': url_for('index', view='year', year=y),
                'future': y > now.year, 'last_month': datetime.datetime(y, 12, 1)} for y in years]
    table = _financials_table(columns, lambda d: d.year - years[0], expenses, incomes, now)
    table.update(title='Financials by Year', column_noun='year')
    return table


DASHBOARD_VIEWS = ('month', 'year', 'all')
# Older links used 'monthly' for a year of monthly columns and 'yearly' for all-time.
LEGACY_VIEW_NAMES = {'monthly': 'year', 'yearly': 'all'}


@app.route('/')
def index():
    now = datetime.datetime.utcnow()
    current_month = _month_start(now)
    view = request.args.get('view')
    view = LEGACY_VIEW_NAMES.get(view, view)
    view = view if view in DASHBOARD_VIEWS else 'month'

    month_start = None
    if view == 'month':
        month_start = _parse_month(request.args.get('month')) or current_month
        month_start = min(month_start, current_month)
        period_start, period_end = month_start, _add_months(month_start, 1)
        prev_start = _add_months(month_start, -1)
        chart_periods, axis_ticks = _build_yearly_chart(month_start.year, selected_month=month_start)
        view_year = month_start.year
        period_label = month_start.strftime('%B %Y')
        period_noun = 'this month'
        compare_label = 'vs ' + prev_start.strftime('%B')
        prev_url = url_for('index', view='month', month=_month_param(prev_start))
        next_url = (url_for('index', view='month', month=_month_param(period_end))
                    if month_start < current_month else None)
    elif view == 'year':
        view_year = min(request.args.get('year', type=int) or now.year, now.year)
        period_start = datetime.datetime(view_year, 1, 1)
        period_end = datetime.datetime(view_year + 1, 1, 1)
        prev_start = datetime.datetime(view_year - 1, 1, 1)
        chart_periods, axis_ticks = _build_yearly_chart(view_year)
        period_label = str(view_year)
        period_noun = 'this year'
        compare_label = f'vs {view_year - 1}'
        prev_url = url_for('index', view='year', year=view_year - 1)
        next_url = url_for('index', view='year', year=view_year + 1) if view_year < now.year else None
    else:
        # All-time: one column per calendar year, so there's no single period to page through.
        view_year = now.year
        period_start = period_end = prev_start = None
        chart_periods, axis_ticks = _build_all_years_chart()
        period_label = 'All-Time'
        period_noun = 'yet'
        compare_label = None
        prev_url = next_url = None

    if period_start is not None:
        incomes = Income.query.filter(
            Income.date >= period_start, Income.date < period_end
        ).order_by(Income.date.desc()).all()
        expenses = Expense.query.filter(
            Expense.date >= period_start, Expense.date < period_end
        ).order_by(Expense.date.desc()).all()
    else:
        incomes = Income.query.order_by(Income.date.desc()).all()
        expenses = Expense.query.order_by(Expense.date.desc()).all()

    expense_rows, total_expenses = _breakdown_rows(_category_totals(expenses))
    income_rows, total_income = _breakdown_rows(_source_totals(incomes))
    place_rows, _ = _breakdown_rows(_place_totals(expenses))
    subcategory_breakdowns, drillable_categories = _subcategory_breakdowns(expenses)

    net_savings = total_income - total_expenses
    savings_rate = (net_savings / total_income * 100) if total_income else None

    if prev_start is not None:
        prev_income_total = expense_tracker.session.query(func.coalesce(func.sum(Income.amount), 0.0)).filter(
            Income.date >= prev_start, Income.date < period_start
        ).scalar()
        prev_expense_total = expense_tracker.session.query(
            func.coalesce(func.sum(Expense.amount - Expense.reimbursed), 0.0)
        ).filter(
            Expense.date >= prev_start, Expense.date < period_start
        ).scalar()
        income_delta_pct = _pct_change(total_income, prev_income_total)
        expense_delta_pct = _pct_change(total_expenses, prev_expense_total)
    else:
        income_delta_pct = None
        expense_delta_pct = None

    budget = _budget_card(month_start, expenses, now) if view == 'month' else None
    if view == 'year':
        matrix = _category_month_matrix(view_year, expenses, incomes, now)
    elif view == 'all':
        matrix = _category_year_matrix(expenses, incomes, now)
    else:
        matrix = None

    income_sources = [s.name for s in IncomeSource.query.order_by(IncomeSource.name).all()]
    expense_categories = [c.name for c in ExpenseCategory.query.order_by(ExpenseCategory.name).all()]
    expense_places = [p.name for p in ExpensePlace.query.order_by(ExpensePlace.name).all()]
    income_usage = dict(
        expense_tracker.session.query(Income.source, func.count(Income.id)).group_by(Income.source).all()
    )
    expense_usage = dict(
        expense_tracker.session.query(Expense.category, func.count(Expense.id)).group_by(Expense.category).all()
    )
    # Keyed by (category name, sub_category name) since Expense only stores names, not the
    # ExpenseSubCategory id, and sub_category names are only unique within their own category.
    expense_subcategory_usage = {
        (category, sub_category): count
        for category, sub_category, count in expense_tracker.session.query(
            Expense.category, Expense.sub_category, func.count(Expense.id)
        ).group_by(Expense.category, Expense.sub_category).all()
    }
    expense_place_usage = dict(
        expense_tracker.session.query(Expense.place, func.count(Expense.id)).group_by(Expense.place).all()
    )
    income_sources_detailed = [
        {'id': s.id, 'name': s.name, 'count': income_usage.get(s.name, 0)}
        for s in IncomeSource.query.order_by(IncomeSource.name).all()
    ]
    expense_categories_all = ExpenseCategory.query.order_by(ExpenseCategory.name).all()
    expense_categories_detailed = [
        {'id': c.id, 'name': c.name, 'count': expense_usage.get(c.name, 0)}
        for c in expense_categories_all
    ]
    category_name_by_id = {c.id: c.name for c in expense_categories_all}
    expense_category_ids = {c.name: c.id for c in expense_categories_all}
    expense_subcategories_detailed = [
        {
            'id': s.id,
            'name': s.name,
            'category_id': s.category_id,
            'count': expense_subcategory_usage.get((category_name_by_id.get(s.category_id), s.name), 0),
        }
        for s in ExpenseSubCategory.query.order_by(ExpenseSubCategory.name).all()
    ]
    expense_places_detailed = [
        {'id': p.id, 'name': p.name, 'count': expense_place_usage.get(p.name, 0)}
        for p in ExpensePlace.query.order_by(ExpensePlace.name).all()
    ]
    export_args = ({'start': period_start.strftime('%Y-%m-%d'), 'end': period_end.strftime('%Y-%m-%d')}
                   if period_start is not None else {})
    # New entries default to a date inside the period being looked at.
    default_entry_date = now if view != 'month' or month_start == current_month else _add_months(month_start, 1) - datetime.timedelta(days=1)
    return render_template(
        'index.html',
        active_page='dashboard',
        view=view,
        view_year=view_year,
        month_value=_month_param(month_start or current_month),
        period_label=period_label,
        period_noun=period_noun,
        compare_label=compare_label,
        prev_url=prev_url,
        next_url=next_url,
        budget=budget,
        matrix=matrix,
        export_args=export_args,
        incomes=incomes,
        expenses=expenses,
        chart_periods=chart_periods,
        axis_ticks=axis_ticks,
        chart_plot_height=CHART_PLOT_HEIGHT,
        today=default_entry_date.strftime('%Y-%m-%d'),
        expense_rows=expense_rows,
        income_rows=income_rows,
        place_rows=place_rows,
        subcategory_breakdowns=subcategory_breakdowns,
        drillable_categories=drillable_categories,
        total_expenses=total_expenses,
        total_income=total_income,
        net_savings=net_savings,
        savings_rate=savings_rate,
        income_delta_pct=income_delta_pct,
        expense_delta_pct=expense_delta_pct,
        donut_radius=DONUT_RADIUS,
        income_sources=income_sources,
        expense_categories=expense_categories,
        expense_places=expense_places,
        expense_category_ids=expense_category_ids,
        income_sources_detailed=income_sources_detailed,
        expense_categories_detailed=expense_categories_detailed,
        expense_subcategories_detailed=expense_subcategories_detailed,
        expense_places_detailed=expense_places_detailed,
    )


@app.route('/save_budgets', methods=['POST'])
def save_budgets():
    """Set budgets from a month onward. A month only gets its own row when its budget differs
    from the month before, so budgets carry forward until changed."""
    month_start = _parse_month(request.form.get('month'))
    if month_start is None:
        flash('Pick a valid month.')
        return _back()

    timeline = _budget_timeline()
    previous_month = _add_months(month_start, -1)
    changed = 0
    for category in ExpenseCategory.query.all():
        raw = request.form.get(f'budget_{category.id}')
        if raw is None:
            continue
        raw = raw.strip().replace(',', '').lstrip('$')
        period = request.form.get(f'period_{category.id}') or 'month'
        if period not in BUDGET_PERIODS:
            period = 'month'
        try:
            amount = float(raw) if raw else None
        except ValueError:
            flash(f'Budget for "{category.name}" must be a number.')
            return _back()
        wanted = {'amount': amount, 'period': period} if amount and amount > 0 else None

        changes = timeline.get(category.id, [])
        if _same_budget(wanted, _budget_on(changes, month_start)):
            continue
        changed += 1
        row = CategoryBudget.query.filter_by(category_id=category.id, month=month_start).first()
        if _same_budget(wanted, _budget_on(changes, previous_month)):
            # Back to what the month before had - this month needs no row of its own.
            if row:
                expense_tracker.session.delete(row)
            continue
        if row is None:
            row = CategoryBudget(category_id=category.id, month=month_start)
            expense_tracker.session.add(row)
        row.amount = wanted['amount'] if wanted else None
        row.period = wanted['period'] if wanted else 'month'

    expense_tracker.session.commit()
    if changed:
        flash(f'Updated {changed} budget(s) from {month_start.strftime("%B %Y")} onward.')
    return _back()


@app.route('/export/<kind>.csv')
def export_csv(kind):
    """The period's expenses or income as a spreadsheet-friendly CSV (start inclusive, end exclusive)."""
    if kind not in ('expenses', 'income'):
        return 'Unknown export.', 404
    try:
        start = datetime.datetime.strptime(request.args['start'], '%Y-%m-%d') if request.args.get('start') else None
        end = datetime.datetime.strptime(request.args['end'], '%Y-%m-%d') if request.args.get('end') else None
    except ValueError:
        return 'Dates must be YYYY-MM-DD.', 400

    model = Expense if kind == 'expenses' else Income
    query = model.query
    if start:
        query = query.filter(model.date >= start)
    if end:
        query = query.filter(model.date < end)

    out = io.StringIO()
    writer = csv.writer(out)
    if kind == 'expenses':
        writer.writerow(['Date', 'Category', 'Subcategory', 'Place', 'Description', 'Tags', 'Charged', 'Paid back', 'Net'])
        for e in query.order_by(Expense.date, Expense.id):
            writer.writerow([e.date.strftime('%Y-%m-%d'), e.category, e.sub_category or '', e.place or '',
                             e.description or '', '; '.join(t.name for t in e.tags),
                             f'{e.amount:.2f}', f'{e.reimbursed or 0:.2f}', f'{e.net_amount:.2f}'])
    else:
        writer.writerow(['Date', 'Source', 'Description', 'Amount'])
        for i in query.order_by(Income.date, Income.id):
            writer.writerow([i.date.strftime('%Y-%m-%d'), i.source, i.description or '', f'{i.amount:.2f}'])

    span = f"{start:%Y-%m-%d}_to_{(end - datetime.timedelta(days=1)):%Y-%m-%d}" if start and end else 'all-time'
    return Response(out.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{kind}_{span}.csv"'})


def _same_budget(a, b):
    if a is None or b is None:
        return a is None and b is None
    return a['period'] == b['period'] and abs(a['amount'] - b['amount']) < CENT


def _back():
    """Return to the page the form was sent from (e.g. the month being looked at), else the dashboard."""
    referrer = urlparse(request.referrer or '')
    if referrer.netloc == request.host and referrer.path.startswith('/'):
        return redirect(referrer.path + (f'?{referrer.query}' if referrer.query else ''))
    return redirect(url_for('index'))


def set_tags(expense, raw):
    """Replace an expense's tags with a comma-separated list, reusing existing tags whatever their
    capitalization so "miami trip" and "Miami Trip" don't become two tags."""
    names, seen = [], set()
    for part in (raw or '').split(','):
        name = ' '.join(part.split())[:50]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    existing = {t.name.lower(): t for t in Tag.query.filter(func.lower(Tag.name).in_(list(seen)))} if seen else {}
    tags = []
    for name in names:
        tag = existing.get(name.lower())
        if tag is None:
            tag = Tag(name=name)
            expense_tracker.session.add(tag)
            existing[name.lower()] = tag
        tags.append(tag)
    expense.tags = tags


@app.context_processor
def inject_tag_names():
    """Every page's tag inputs suggest from the same list."""
    return {'all_tag_names': [t.name for t in Tag.query.order_by(Tag.name)]}


# A manual account's balance counts as overdue once it's missing for a month that has ended, or
# for the current month in its last few days (balances are month-end snapshots).
BALANCE_REMINDER_DAYS = 3


def _accounts_detailed(now):
    """Every account with its latest balance, the month that balance is for, whether it syncs from
    a bank, and whether a manual one is due for an update."""
    current_month = _month_start(now)
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day
    due_month = current_month if days_left < BALANCE_REMINDER_DAYS else _add_months(current_month, -1)
    latest = {}
    counts = {}
    for b in AccountBalance.query.order_by(AccountBalance.date).all():
        latest[b.account_id] = b
        counts[b.account_id] = counts.get(b.account_id, 0) + 1
    synced = {pa.account_id for pa in PlaidAccount.query.filter(PlaidAccount.account_id.isnot(None)).all()}
    accounts = []
    for a in Account.query.order_by(Account.name).all():
        balance = latest.get(a.id)
        accounts.append({
            'id': a.id,
            'name': a.name,
            'account_type': a.account_type,
            'latest_balance': balance.balance if balance else None,
            'latest_month': balance.date if balance else None,
            'balance_count': counts.get(a.id, 0),
            'plaid_linked': a.id in synced,
            'needs_update': a.id not in synced and (balance is None or balance.date < due_month),
        })
    return accounts


@app.context_processor
def inject_balance_reminders():
    """Count for the Net Worth tab's badge: manual accounts (ones no bank syncs) that are due."""
    return {'balance_reminder_count': sum(1 for a in _accounts_detailed(datetime.datetime.utcnow()) if a['needs_update'])}


@app.route('/net-worth')
def net_worth():
    now = datetime.datetime.utcnow()
    chart = _build_net_worth_chart()
    delta_pct = None
    if chart and chart['prev_net_worth']:
        delta_pct = (chart['current_net_worth'] - chart['prev_net_worth']) / abs(chart['prev_net_worth']) * 100
    return render_template(
        'net_worth.html',
        active_page='net_worth',
        net_worth=chart,
        net_worth_delta_pct=delta_pct,
        accounts_detailed=_accounts_detailed(now),
        plaid_status=plaid_sync.dashboard_status(),
        balance_history=_balance_history(),
        account_type_labels=ACCOUNT_TYPE_LABELS,
        account_types=ACCOUNT_TYPES,
        current_month_value=now.strftime('%Y-%m'),
        chart_plot_height=CHART_PLOT_HEIGHT,
    )


def _parse_form_date(date_str):
    """Parse a yyyy-mm-dd form date, falling back to today (midnight) when blank.

    Always normalized to midnight so entries compare consistently regardless
    of what time of day they were actually submitted - otherwise two entries
    dated "today" could tiebreak on time-of-day instead of insertion order.
    """
    if not date_str:
        now = datetime.datetime.utcnow()
        return datetime.datetime(now.year, now.month, now.day), None
    try:
        return datetime.datetime.strptime(date_str, '%Y-%m-%d'), None
    except ValueError:
        return None, 'Date must be a valid date.'


@app.route('/add_expense', methods=['POST'])
def add_expense():
    expense_id = request.form.get('id')
    amount = request.form.get('amount')
    category = request.form.get('category')
    sub_category = (request.form.get('sub_category') or '').strip() or 'Misc'
    place = (request.form.get('place') or '').strip() or None
    description = request.form.get('description')

    if not amount or not category:
        flash('Amount and category are required for an expense.')
        return _back()

    try:
        amount = float(amount)
    except ValueError:
        flash('Amount must be a number.')
        return _back()

    entry_date, error = _parse_form_date(request.form.get('date'))
    if error:
        flash(error)
        return _back()

    # Place is free-typed with suggestions rather than picked from a locked list, so it grows
    # the lookup table on its own instead of requiring a separate "add" step like category does.
    if place and not ExpensePlace.query.filter_by(name=place).first():
        expense_tracker.session.add(ExpensePlace(name=place))

    if expense_id:
        expense = Expense.query.get_or_404(expense_id)
        if amount < expense.reimbursed:
            flash(f'${expense.reimbursed:,.2f} has already been paid back toward this expense, '
                  'so its amount can\'t be lower than that.')
            return _back()
        expense.amount = amount
        expense.category = category
        expense.sub_category = sub_category
        expense.place = place
        expense.description = description
        expense.date = entry_date
        for part in expense.split_group:
            # The parts of a split are one purchase: they share its date and place.
            part.date, part.place = entry_date, place
    else:
        expense = Expense(amount=amount, category=category, sub_category=sub_category, place=place, description=description, date=entry_date)
        expense_tracker.session.add(expense)
    set_tags(expense, request.form.get('tags'))

    expense_tracker.session.commit()

    return _back()

@app.route('/add_income', methods=['POST'])
def add_income():
    income_id = request.form.get('id')
    amount = request.form.get('amount')
    source = request.form.get('source')
    description = request.form.get('description')

    if not amount or not source:
        flash('Amount and source are required.')
        return _back()
    try:
        amount = float(amount)
    except ValueError:
        flash('Amount must be a number.')
        return _back()

    entry_date, error = _parse_form_date(request.form.get('date'))
    if error:
        flash(error)
        return _back()

    if income_id:
        income = Income.query.get_or_404(income_id)
        income.amount = amount
        income.source = source
        income.description = description
        income.date = entry_date
    else:
        expense_tracker.session.add(Income(amount=amount, source=source, description=description, date=entry_date))

    expense_tracker.session.commit()
    return _back()


@app.route('/delete_income/<int:income_id>', methods=['POST'])
def delete_income(income_id):
    income = Income.query.get_or_404(income_id)
    # Its bank line stays reviewed (as ignored, restorable from the review page) rather than reappearing.
    BankTransaction.query.filter_by(income_id=income.id).update({'income_id': None, 'status': 'ignored'})
    expense_tracker.session.delete(income)
    expense_tracker.session.commit()
    return _back()


@app.route('/delete_expense/<int:expense_id>', methods=['POST'])
def delete_expense(expense_id):
    expense = Expense.query.get_or_404(expense_id)
    if expense.split_parent is not None:
        # Removing one part of a split folds its amount back into the first part, so the purchase
        # still matches what the bank charged. (Deleting the first part deletes the whole purchase.)
        if Reimbursement.query.filter_by(expense_id=expense.id).first():
            flash('Money has been paid back toward that part - undo the payback first.')
            return _back()
        expense.split_parent.amount += expense.amount
        expense_tracker.session.delete(expense)
        expense_tracker.session.commit()
        return _back()
    for part in reversed(expense.split_group):
        for reimbursement in Reimbursement.query.filter_by(expense_id=part.id).all():
            # The money still came in, so its bank line goes back to the inbox to be filed again.
            BankTransaction.query.filter_by(reimbursement_id=reimbursement.id).update(
                {'reimbursement_id': None, 'status': 'new', 'reviewed_at': None})
            expense_tracker.session.delete(reimbursement)
        BankTransaction.query.filter_by(expense_id=part.id).update({'expense_id': None, 'status': 'ignored'})
        expense_tracker.session.delete(part)
    expense_tracker.session.commit()
    return _back()


def _safe_next(value, fallback):
    """A local path to return to after a form, never another site."""
    if value and value.startswith('/') and not value.startswith('//'):
        return value
    return fallback


@app.route('/expenses/<int:expense_id>/split', methods=['GET', 'POST'])
def split_expense(expense_id):
    """Divide one purchase - say a Target run - between categories. The parts must add up to the
    purchase, so the bank line still matches."""
    group = Expense.query.get_or_404(expense_id).split_group
    first = group[0]
    total = round(sum(p.amount for p in group), 2)
    back = _safe_next(request.values.get('next'), url_for('index', view='month', month=_month_param(first.date)))
    categories = {c.name: [s.name for s in ExpenseSubCategory.query.filter_by(category_id=c.id).order_by(ExpenseSubCategory.name)]
                  for c in ExpenseCategory.query.order_by(ExpenseCategory.name)}

    if request.method == 'POST':
        error, parts = _read_split_form(request.form, group, categories, total)
        if error:
            flash(error)
            return redirect(url_for('split_expense', expense_id=first.id, next=back))
        by_id = {p.id: p for p in group}
        kept = set()
        for index, (part_id, category, sub_category, amount) in enumerate(parts):
            part = by_id.get(part_id) if part_id else None
            if index == 0:
                part = first  # the first row is always the original purchase
            if part is None:
                part = Expense(date=first.date, place=first.place, description=first.description, split_parent=first)
                part.tags = list(first.tags)
                expense_tracker.session.add(part)
            part.category, part.sub_category, part.amount = category, sub_category, amount
            kept.add(part.id)
        for part in group[1:]:
            if part.id not in kept:
                expense_tracker.session.delete(part)
        expense_tracker.session.commit()
        flash(f'Split {money(total)} into {len(parts)} parts.' if len(parts) > 1 else 'Merged back into one expense.')
        return redirect(back)

    return render_template('split.html', active_page='dashboard', first=first, group=group, total=total,
                           categories=categories, back=back)


def _read_split_form(form, group, categories, total):
    """(error, [(part_id, category, sub_category, amount)]) from the split form's rows."""
    ids, cats, subs, amounts = (form.getlist(k) for k in ('part_id', 'category', 'sub_category', 'amount'))
    by_id = {p.id: p for p in group}
    parts = []
    for part_id, category, sub_category, raw in zip(ids, cats, subs, amounts):
        raw = (raw or '').strip().replace(',', '').lstrip('$')
        if not raw and not category:
            continue  # an empty row added and never filled
        try:
            amount = round(float(raw), 2)
        except ValueError:
            return 'Every part needs an amount.', None
        if amount <= 0:
            return 'Every part needs an amount above $0.', None
        if category not in categories:
            return 'Pick a category for every part.', None
        sub_category = sub_category if sub_category in categories[category] else 'Misc'
        part = by_id.get(int(part_id)) if part_id.isdigit() else None
        if part is not None and amount < (part.reimbursed or 0) - CENT:
            return (f'{money(part.reimbursed)} has been paid back toward the {part.category} part, '
                    'so it can\'t be less than that.'), None
        parts.append((part.id if part else None, category, sub_category, amount))
    if not parts or parts[0][0] != group[0].id:
        return 'The first part is the original purchase - change its category or amount, but keep it.', None
    if abs(sum(p[3] for p in parts) - total) > CENT:
        return f'The parts add up to {money(sum(p[3] for p in parts))}, but the purchase was {money(total)}.', None
    kept = {p[0] for p in parts}
    for part in group[1:]:
        if part.id not in kept and Reimbursement.query.filter_by(expense_id=part.id).first():
            return f'Money has been paid back toward the {part.category} part, so it can\'t be removed.', None
    return None, parts


@app.route('/add_income_source', methods=['POST'])
def add_income_source():
    name = (request.form.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required.'}), 400

    existing = IncomeSource.query.filter_by(name=name).first()
    if existing:
        return jsonify({'id': existing.id, 'name': existing.name}), 200

    source = IncomeSource(name=name)
    expense_tracker.session.add(source)
    expense_tracker.session.commit()
    return jsonify({'id': source.id, 'name': source.name}), 201


@app.route('/add_expense_category', methods=['POST'])
def add_expense_category():
    name = (request.form.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required.'}), 400

    existing = ExpenseCategory.query.filter_by(name=name).first()
    if existing:
        return jsonify({'id': existing.id, 'name': existing.name}), 200

    category = ExpenseCategory(name=name)
    expense_tracker.session.add(category)
    expense_tracker.session.commit()
    return jsonify({'id': category.id, 'name': category.name}), 201


@app.route('/add_expense_subcategory', methods=['POST'])
def add_expense_subcategory():
    name = (request.form.get('name') or '').strip()
    category_id = request.form.get('category_id', type=int)

    if not name or not category_id:
        return jsonify({'error': 'Name and category are required.'}), 400

    if not ExpenseCategory.query.get(category_id):
        return jsonify({'error': 'Category not found.'}), 400

    existing = ExpenseSubCategory.query.filter_by(category_id=category_id, name=name).first()
    if existing:
        return jsonify({'id': existing.id, 'name': existing.name}), 200

    subcategory = ExpenseSubCategory(category_id=category_id, name=name)
    expense_tracker.session.add(subcategory)
    expense_tracker.session.commit()
    return jsonify({'id': subcategory.id, 'name': subcategory.name}), 201

@app.route('/add_expense_place', methods=['POST'])
def add_expense_place():
    name = (request.form.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Name is required.'}), 400

    existing = ExpensePlace.query.filter_by(name=name).first()
    if existing:
        return jsonify({'id': existing.id, 'name': existing.name}), 200

    place = ExpensePlace(name=name)
    expense_tracker.session.add(place)
    expense_tracker.session.commit()
    return jsonify({'id': place.id, 'name': place.name}), 201

@app.route('/rename_income_source/<int:source_id>', methods=['POST'])
def rename_income_source(source_id):
    new_name = (request.form.get('name') or '').strip()
    source = IncomeSource.query.get_or_404(source_id)

    if not new_name:
        flash('Name cannot be empty.')
        return _back()

    old_name = source.name
    if new_name == old_name:
        return _back()

    existing = IncomeSource.query.filter_by(name=new_name).first()
    if existing and existing.id != source.id:
        # Merge: reassign every entry using the old name, then drop the now-redundant row.
        Income.query.filter_by(source=old_name).update({'source': new_name})
        expense_tracker.session.delete(source)
        flash(f'Merged "{old_name}" into existing source "{new_name}".')
    else:
        source.name = new_name
        Income.query.filter_by(source=old_name).update({'source': new_name})
        flash(f'Renamed "{old_name}" to "{new_name}".')
    ReviewRule.query.filter_by(income_source=old_name).update({'income_source': new_name})

    expense_tracker.session.commit()
    return _back()


@app.route('/delete_income_source/<int:source_id>', methods=['POST'])
def delete_income_source(source_id):
    source = IncomeSource.query.get_or_404(source_id)
    in_use = Income.query.filter_by(source=source.name).first() is not None
    if in_use:
        flash(f'"{source.name}" is used by existing income entries - rename it instead, or edit those entries first.')
        return _back()

    expense_tracker.session.delete(source)
    expense_tracker.session.commit()
    flash(f'Deleted source "{source.name}".')
    return _back()


@app.route('/rename_expense_category/<int:category_id>', methods=['POST'])
def rename_expense_category(category_id):
    new_name = (request.form.get('name') or '').strip()
    category = ExpenseCategory.query.get_or_404(category_id)

    if not new_name:
        flash('Name cannot be empty.')
        return _back()

    old_name = category.name
    if new_name == old_name:
        return _back()

    existing = ExpenseCategory.query.filter_by(name=new_name).first()
    if existing and existing.id != category.id:
        Expense.query.filter_by(category=old_name).update({'category': new_name})
        target_subcategory_names = {s.name for s in ExpenseSubCategory.query.filter_by(category_id=existing.id)}
        for subcategory in ExpenseSubCategory.query.filter_by(category_id=category.id).all():
            if subcategory.name in target_subcategory_names:
                expense_tracker.session.delete(subcategory)
            else:
                subcategory.category_id = existing.id
        # The category being merged into keeps its own budgets.
        CategoryBudget.query.filter_by(category_id=category.id).delete()
        expense_tracker.session.delete(category)
        flash(f'Merged "{old_name}" into existing category "{new_name}".')
    else:
        category.name = new_name
        Expense.query.filter_by(category=old_name).update({'category': new_name})
        flash(f'Renamed "{old_name}" to "{new_name}".')
    PlaidCategoryMap.query.filter_by(category=old_name).update({'category': new_name})
    ReviewRule.query.filter_by(category=old_name).update({'category': new_name})

    expense_tracker.session.commit()
    return _back()


@app.route('/delete_expense_category/<int:category_id>', methods=['POST'])
def delete_expense_category(category_id):
    category = ExpenseCategory.query.get_or_404(category_id)
    in_use = Expense.query.filter_by(category=category.name).first() is not None
    if in_use:
        flash(f'"{category.name}" is used by existing expense entries - rename it instead, or edit those entries first.')
        return _back()

    CategoryBudget.query.filter_by(category_id=category.id).delete()
    ExpenseSubCategory.query.filter_by(category_id=category.id).delete()
    expense_tracker.session.delete(category)
    expense_tracker.session.commit()
    flash(f'Deleted category "{category.name}".')
    return _back()


@app.route('/rename_expense_subcategory/<int:subcategory_id>', methods=['POST'])
def rename_expense_subcategory(subcategory_id):
    new_name = (request.form.get('name') or '').strip()
    subcategory = ExpenseSubCategory.query.get_or_404(subcategory_id)
    category = ExpenseCategory.query.get_or_404(subcategory.category_id)

    if not new_name:
        flash('Name cannot be empty.')
        return _back()

    old_name = subcategory.name
    if new_name == old_name:
        return _back()

    # Uniqueness is scoped to the category, so only a subcategory under the same category collides.
    existing = ExpenseSubCategory.query.filter_by(category_id=subcategory.category_id, name=new_name).first()
    if existing and existing.id != subcategory.id:
        Expense.query.filter_by(category=category.name, sub_category=old_name).update({'sub_category': new_name})
        expense_tracker.session.delete(subcategory)
        flash(f'Merged "{old_name}" into existing subcategory "{new_name}".')
    else:
        subcategory.name = new_name
        Expense.query.filter_by(category=category.name, sub_category=old_name).update({'sub_category': new_name})
        flash(f'Renamed "{old_name}" to "{new_name}".')
    PlaidCategoryMap.query.filter_by(category=category.name, sub_category=old_name).update({'sub_category': new_name})
    ReviewRule.query.filter_by(category=category.name, sub_category=old_name).update({'sub_category': new_name})

    expense_tracker.session.commit()
    return _back()


@app.route('/delete_expense_subcategory/<int:subcategory_id>', methods=['POST'])
def delete_expense_subcategory(subcategory_id):
    subcategory = ExpenseSubCategory.query.get_or_404(subcategory_id)
    category = ExpenseCategory.query.get_or_404(subcategory.category_id)
    in_use = Expense.query.filter_by(category=category.name, sub_category=subcategory.name).first() is not None
    if in_use:
        flash(f'"{subcategory.name}" is used by existing expense entries - rename it instead, or edit those entries first.')
        return _back()

    expense_tracker.session.delete(subcategory)
    expense_tracker.session.commit()
    flash(f'Deleted subcategory "{subcategory.name}".')
    return _back()


@app.route('/rename_expense_place/<int:place_id>', methods=['POST'])
def rename_expense_place(place_id):
    new_name = (request.form.get('name') or '').strip()
    place = ExpensePlace.query.get_or_404(place_id)

    if not new_name:
        flash('Name cannot be empty.')
        return _back()

    old_name = place.name
    if new_name == old_name:
        return _back()

    existing = ExpensePlace.query.filter_by(name=new_name).first()
    if existing and existing.id != place.id:
        Expense.query.filter_by(place=old_name).update({'place': new_name})
        expense_tracker.session.delete(place)
        flash(f'Merged "{old_name}" into existing place "{new_name}".')
    else:
        place.name = new_name
        Expense.query.filter_by(place=old_name).update({'place': new_name})
        flash(f'Renamed "{old_name}" to "{new_name}".')
    ReviewRule.query.filter_by(place=old_name).update({'place': new_name})

    expense_tracker.session.commit()
    return _back()


@app.route('/delete_expense_place/<int:place_id>', methods=['POST'])
def delete_expense_place(place_id):
    place = ExpensePlace.query.get_or_404(place_id)
    in_use = Expense.query.filter_by(place=place.name).first() is not None
    if in_use:
        flash(f'"{place.name}" is used by existing expense entries - rename it instead, or edit those entries first.')
        return _back()

    expense_tracker.session.delete(place)
    expense_tracker.session.commit()
    flash(f'Deleted place "{place.name}".')
    return _back()


@app.route('/add_account', methods=['POST'])
def add_account():
    name = (request.form.get('name') or '').strip()
    account_type = request.form.get('account_type')
    if not name or account_type not in ACCOUNT_TYPES:
        flash('Account name and a valid type are required.')
        return _back()
    if Account.query.filter_by(name=name).first():
        flash(f'"{name}" already exists.')
        return _back()

    expense_tracker.session.add(Account(name=name, account_type=account_type))
    expense_tracker.session.commit()
    flash(f'Added account "{name}".')
    return _back()


@app.route('/rename_account/<int:account_id>', methods=['POST'])
def rename_account(account_id):
    new_name = (request.form.get('name') or '').strip()
    account = Account.query.get_or_404(account_id)
    if not new_name:
        flash('Name cannot be empty.')
        return _back()
    if new_name == account.name:
        return _back()

    existing = Account.query.filter_by(name=new_name).first()
    if existing:
        # Merge - e.g. folding an account Plaid auto-created into a manual one that has the
        # history. On months both have a balance, the account being merged into wins.
        if (PlaidAccount.query.filter_by(account_id=account.id).first()
                and PlaidAccount.query.filter_by(account_id=existing.id).first()):
            flash(f'"{account.name}" and "{new_name}" are both synced from Plaid, so they can\'t be merged.')
            return _back()
        target_months = {b.date for b in AccountBalance.query.filter_by(account_id=existing.id)}
        for b in AccountBalance.query.filter_by(account_id=account.id).all():
            if b.date in target_months:
                expense_tracker.session.delete(b)
            else:
                b.account_id = existing.id
        PlaidAccount.query.filter_by(account_id=account.id).update({'account_id': existing.id})
        expense_tracker.session.delete(account)
        expense_tracker.session.commit()
        flash(f'Merged "{account.name}" into "{new_name}".')
        return _back()

    account.name = new_name
    expense_tracker.session.commit()
    flash(f'Renamed account to "{new_name}".')
    return _back()


@app.route('/delete_account/<int:account_id>', methods=['POST'])
def delete_account(account_id):
    account = Account.query.get_or_404(account_id)
    removed = AccountBalance.query.filter_by(account_id=account.id).delete()
    PlaidAccount.query.filter_by(account_id=account.id).update({'account_id': None})
    expense_tracker.session.delete(account)
    expense_tracker.session.commit()
    flash(f'Deleted account "{account.name}"' + (f' and its {removed} recorded balance(s).' if removed else '.'))
    return _back()


@app.route('/update_month_balances', methods=['POST'])
def update_month_balances():
    """Edit a recorded month in place: a changed number updates that balance, a blank one removes it."""
    month_date = _parse_month(request.form.get('month'))
    if month_date is None:
        flash('Pick a valid month.')
        return _back()

    for row in AccountBalance.query.filter_by(date=month_date).all():
        raw = request.form.get(f'balance_{row.account_id}')
        if raw is None:
            continue
        raw = raw.strip()
        if not raw:
            expense_tracker.session.delete(row)
            continue
        try:
            row.balance = float(raw)
        except ValueError:
            flash('Balances must be numbers.')
            return _back()

    expense_tracker.session.commit()
    flash(f'Updated balances for {month_date.strftime("%B %Y")}.')
    return _back()


@app.route('/delete_month_balances', methods=['POST'])
def delete_month_balances():
    month_date = _parse_month(request.form.get('month'))
    if month_date is None:
        flash('Pick a valid month.')
        return _back()

    removed = AccountBalance.query.filter_by(date=month_date).delete()
    expense_tracker.session.commit()
    flash(f'Deleted {removed} balance(s) for {month_date.strftime("%B %Y")}.')
    return _back()


@app.route('/save_balances', methods=['POST'])
def save_balances():
    month_date = _parse_month(request.form.get('month'))
    if month_date is None:
        flash('Pick a valid month.')
        return _back()

    saved = 0
    for account in Account.query.all():
        raw = (request.form.get(f'balance_{account.id}') or '').strip()
        if not raw:
            continue
        try:
            balance = float(raw)
        except ValueError:
            flash(f'Balance for "{account.name}" must be a number.')
            return _back()

        existing = AccountBalance.query.filter_by(account_id=account.id, date=month_date).first()
        if existing:
            existing.balance = balance
        else:
            expense_tracker.session.add(AccountBalance(account_id=account.id, date=month_date, balance=balance))
        saved += 1

    expense_tracker.session.commit()
    flash(f'Saved {saved} balance(s) for {month_date.strftime("%B %Y")}.')
    return _back()


# Validated categorical hues (dark-mode steps, checked against this app's card
# surface #10141d) for the breakdown donut charts - fixed order, never cycled.
DONUT_COLORS = ['#3987e5', '#d95926', '#199e70', '#c98500', '#d55181', '#008300', '#9085e9']
DONUT_OTHER_COLOR = '#7b8492'  # matches --text-muted; used for the folded "Other" slice
DONUT_MAX_SLICES = len(DONUT_COLORS)
DONUT_RADIUS = 70
DONUT_CIRCUMFERENCE = 2 * math.pi * DONUT_RADIUS
DONUT_GAP = 3  # stroke-dasharray units of breathing room between adjacent slices


def _breakdown_rows(totals):
    total = sum(totals.values())
    max_value = max(totals.values(), default=0)

    # Past the token ceiling, fold the smallest slices into a single "Other" slice
    # instead of generating more hues - a categorical palette only has so many
    # CVD-distinct slots, and beyond them a new hue is indistinguishable from an
    # existing one anyway.
    sorted_items = sorted(totals.items(), key=lambda item: item[1], reverse=True)
    if len(sorted_items) > DONUT_MAX_SLICES:
        head, tail = sorted_items[:DONUT_MAX_SLICES], sorted_items[DONUT_MAX_SLICES:]
        sorted_items = head + [('Other', sum(amount for _, amount in tail))]

    rows = []
    cumulative_length = 0.0
    for index, (name, amount) in enumerate(sorted_items):
        pct = (amount / total * 100) if total else 0
        segment_length = pct / 100 * DONUT_CIRCUMFERENCE
        # A lone slice fills the whole ring, so it shouldn't have a gap carved out of it.
        visible_length = max(segment_length - DONUT_GAP, 0) if len(sorted_items) > 1 else segment_length
        rows.append({
            'label': name,
            'amount': amount,
            'pct_of_total': pct,
            'bar_pct': (amount / max_value * 100) if max_value else 0,
            'color': DONUT_COLORS[index] if index < len(DONUT_COLORS) else DONUT_OTHER_COLOR,
            'dash_array': f'{visible_length:.2f} {max(DONUT_CIRCUMFERENCE - visible_length, 0):.2f}',
            'dash_offset': round(-cumulative_length, 2),
        })
        cumulative_length += segment_length

    return rows, total


@app.route('/breakdown')
def breakdown():
    # The breakdown page merged into the dashboard - keep old links/bookmarks working.
    args = {'view': 'year'}
    year = request.args.get('year', type=int)
    if year:
        args['year'] = year
    return redirect(url_for('index', **args))


# Imported last: they register routes on `app` and import the models defined above.
import plaid_sync  # noqa: E402
import review  # noqa: E402
import tags  # noqa: E402
