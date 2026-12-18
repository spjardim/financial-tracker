"""Tags: labels that cut across categories ("Miami trip", "Tax deductible"). Each tag's page shows
what everything under it cost, split by category, and can tag a whole date range at once - the
quick way to tag a trip after the fact."""
import datetime

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import func

from app import (
    app, expense_tracker as db, Expense, Tag, expense_tag, _breakdown_rows, _category_totals, DONUT_RADIUS,
)


@app.route('/tags')
def tags_index():
    totals = {
        tag_id: (count, total, first, last)
        for tag_id, count, total, first, last in db.session.query(
            expense_tag.c.tag_id, func.count(Expense.id), func.sum(Expense.amount - Expense.reimbursed),
            func.min(Expense.date), func.max(Expense.date),
        ).join(Expense, Expense.id == expense_tag.c.expense_id).group_by(expense_tag.c.tag_id)
    }
    rows = []
    for tag in Tag.query.order_by(Tag.name):
        count, total, first, last = totals.get(tag.id, (0, 0.0, None, None))
        rows.append({'tag': tag, 'count': count, 'total': total or 0.0, 'first': first, 'last': last})
    # Most recently used first - a trip just taken is what's being looked for.
    rows.sort(key=lambda r: (r['last'] is None, -(r['last'] or datetime.datetime.min).toordinal(), r['tag'].name.lower()))
    return render_template('tags.html', active_page='tags', rows=rows)


@app.route('/tags/new', methods=['POST'])
def tags_create():
    name = ' '.join((request.form.get('name') or '').split())[:50]
    if not name:
        flash('Give the tag a name.')
        return redirect(url_for('tags_index'))
    tag = Tag.query.filter(func.lower(Tag.name) == name.lower()).first()
    if tag is None:
        tag = Tag(name=name)
        db.session.add(tag)
        db.session.commit()
    return redirect(url_for('tag_detail', tag_id=tag.id))


@app.route('/tags/<int:tag_id>')
def tag_detail(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    expenses = tag.expenses.order_by(Expense.date.desc(), Expense.id.desc()).all()
    category_rows, total = _breakdown_rows(_category_totals(expenses))

    start, end = _parse_day(request.args.get('start')), _parse_day(request.args.get('end'))
    candidates = None
    if start and end:
        if end < start:
            start, end = end, start
        tagged = {e.id for e in expenses}
        candidates = [
            e for e in Expense.query.filter(Expense.date >= start, Expense.date <= end)
            .order_by(Expense.date, Expense.id) if e.id not in tagged
        ]

    return render_template(
        'tag_detail.html', active_page='tags', tag=tag, expenses=expenses, total=total,
        category_rows=category_rows, donut_radius=DONUT_RADIUS,
        first=expenses[-1].date if expenses else None, last=expenses[0].date if expenses else None,
        start=start, end=end, candidates=candidates,
    )


@app.route('/tags/<int:tag_id>/add', methods=['POST'])
def tag_add_expenses(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    ids = [int(i) for i in request.form.getlist('expense_id') if i.isdigit()]
    added = 0
    for expense in Expense.query.filter(Expense.id.in_(ids)).all() if ids else []:
        if tag not in expense.tags:
            expense.tags.append(tag)
            added += 1
    db.session.commit()
    flash(f'Tagged {added} expense(s) "{tag.name}".')
    return redirect(url_for('tag_detail', tag_id=tag.id))


@app.route('/tags/<int:tag_id>/remove/<int:expense_id>', methods=['POST'])
def tag_remove_expense(tag_id, expense_id):
    tag = Tag.query.get_or_404(tag_id)
    expense = Expense.query.get_or_404(expense_id)
    if tag in expense.tags:
        expense.tags.remove(tag)
        db.session.commit()
    return redirect(url_for('tag_detail', tag_id=tag.id))


@app.route('/tags/<int:tag_id>/rename', methods=['POST'])
def tag_rename(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    name = ' '.join((request.form.get('name') or '').split())[:50]
    if not name or name == tag.name:
        return redirect(url_for('tag_detail', tag_id=tag.id))
    other = Tag.query.filter(func.lower(Tag.name) == name.lower(), Tag.id != tag.id).first()
    if other:
        # Merge: everything tagged with this one moves to the existing tag.
        for expense in tag.expenses.all():
            if other not in expense.tags:
                expense.tags.append(other)
            expense.tags.remove(tag)
        db.session.delete(tag)
        db.session.commit()
        flash(f'Merged into "{other.name}".')
        return redirect(url_for('tag_detail', tag_id=other.id))
    tag.name = name
    db.session.commit()
    return redirect(url_for('tag_detail', tag_id=tag.id))


@app.route('/tags/<int:tag_id>/delete', methods=['POST'])
def tag_delete(tag_id):
    tag = Tag.query.get_or_404(tag_id)
    for expense in tag.expenses.all():
        expense.tags.remove(tag)
    db.session.delete(tag)
    db.session.commit()
    flash(f'Deleted tag "{tag.name}". The expenses themselves are unchanged.')
    return redirect(url_for('tags_index'))


def _parse_day(value):
    try:
        return datetime.datetime.strptime(value or '', '%Y-%m-%d')
    except ValueError:
        return None
