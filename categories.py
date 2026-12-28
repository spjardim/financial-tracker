"""Categories page: add, rename, delete and rearrange categories and subcategories. Expenses, review
rules and Plaid mappings store category names rather than ids, so every move rewrites all of them."""
import datetime

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import func

from app import (
    app, expense_tracker as db, CategoryBudget, Expense, ExpenseCategory, ExpenseSubCategory,
    PlaidCategoryMap, ReviewRule, Tag,
)


@app.route('/categories')
def categories_index():
    usage = {}
    for category, sub_category, count, total in db.session.query(
        Expense.category, func.coalesce(Expense.sub_category, 'Misc'), func.count(Expense.id),
        func.sum(Expense.amount - Expense.reimbursed),
    ).group_by(Expense.category, func.coalesce(Expense.sub_category, 'Misc')):
        usage.setdefault(category, {})[sub_category] = (count, total or 0.0)

    budgets = {}
    for budget in (CategoryBudget.query.filter(CategoryBudget.month <= datetime.datetime.now())
                   .order_by(CategoryBudget.month)):
        budgets[budget.category_id] = budget

    subcategories = {}
    for sub in ExpenseSubCategory.query.order_by(ExpenseSubCategory.name):
        subcategories.setdefault(sub.category_id, []).append(sub)

    rows = []
    for category in ExpenseCategory.query.order_by(ExpenseCategory.name):
        used = usage.get(category.name, {})
        budget = budgets.get(category.id)
        rows.append({
            'category': category,
            'count': sum(count for count, _ in used.values()),
            'total': sum(total for _, total in used.values()),
            'budget': budget if budget and budget.amount is not None else None,
            # Misc is where expenses without a subcategory go, not something to rename or move.
            'subcategories': [
                {'sub': sub, 'count': used.get(sub.name, (0, 0.0))[0], 'total': used.get(sub.name, (0, 0.0))[1]}
                for sub in subcategories.get(category.id, []) if sub.name != 'Misc'
            ],
            'misc': used.get('Misc'),
        })
    return render_template('categories.html', active_page='categories', rows=rows)


@app.route('/categories/new', methods=['POST'])
def category_create():
    name = _clean_name()
    if not name:
        flash('Give the category a name.')
    elif _category_named(name):
        flash(f'You already have a category called "{_category_named(name).name}".')
    else:
        db.session.add(ExpenseCategory(name=name))
        db.session.commit()
        flash(f'Added category "{name}".')
    return redirect(url_for('categories_index'))


@app.route('/categories/<int:category_id>/subcategories/new', methods=['POST'])
def subcategory_create(category_id):
    category = ExpenseCategory.query.get_or_404(category_id)
    name = _clean_name()
    if not name:
        flash('Give the subcategory a name.')
    elif name.lower() == 'misc' or _subcategory_named(category, name):
        flash(f'{category.name} already has a subcategory called "{name}".')
    else:
        db.session.add(ExpenseSubCategory(category_id=category.id, name=name))
        db.session.commit()
    return redirect(url_for('categories_index'))


@app.route('/subcategories/<int:subcategory_id>/move', methods=['POST'])
def subcategory_move(subcategory_id):
    """Move a subcategory and its expenses under another category, or make it a category of its own."""
    sub = ExpenseSubCategory.query.get_or_404(subcategory_id)
    source = ExpenseCategory.query.get_or_404(sub.category_id)
    name = sub.name
    if name == 'Misc':
        flash("Misc can't be moved.")
        return redirect(url_for('categories_index'))

    if request.form.get('category_id') == 'own':
        existing = _category_named(name)
        if existing:
            flash(f'You already have a category called "{existing.name}".')
            return redirect(url_for('categories_index'))
        db.session.add(ExpenseCategory(name=name))
        _refile(source.name, name, name, 'Misc')
        db.session.delete(sub)
        flash(f'"{name}" is now its own category.')
    else:
        target = ExpenseCategory.query.get_or_404(request.form.get('category_id', type=int) or 0)
        if target.id == source.id:
            return redirect(url_for('categories_index'))
        existing = _subcategory_named(target, name)
        _refile(source.name, name, target.name, existing.name if existing else name)
        if existing:
            db.session.delete(sub)
        else:
            sub.category_id = target.id
        flash(f'Moved "{name}" from {source.name} to {target.name}.')
    db.session.commit()
    return redirect(url_for('categories_index'))


@app.route('/categories/<int:category_id>/nest', methods=['POST'])
def category_nest(category_id):
    """Turn a category into a subcategory of another. There are only two levels, so its own
    subcategories become tags on their expenses instead of being lost."""
    category = ExpenseCategory.query.get_or_404(category_id)
    parent = ExpenseCategory.query.get_or_404(request.form.get('category_id', type=int) or 0)
    if parent.id == category.id or category.name.lower() == 'misc':
        flash("That category can't be moved there.")
        return redirect(url_for('categories_index'))

    tags = {}
    for expense in Expense.query.filter_by(category=category.name).all():
        label = expense.sub_category
        if label and label != 'Misc':
            if label.lower() not in tags:
                tag = Tag.query.filter(func.lower(Tag.name) == label.lower()).first()
                if tag is None:
                    tag = Tag(name=label[:50])
                    db.session.add(tag)
                tags[label.lower()] = tag
            if tags[label.lower()] not in expense.tags:
                expense.tags.append(tags[label.lower()])

    existing = _subcategory_named(parent, category.name)
    name = existing.name if existing else category.name
    if not existing:
        db.session.add(ExpenseSubCategory(category_id=parent.id, name=name))
    db.session.flush()
    _refile(category.name, None, parent.name, name)
    CategoryBudget.query.filter_by(category_id=category.id).delete()
    ExpenseSubCategory.query.filter_by(category_id=category.id).delete()
    db.session.delete(category)
    db.session.commit()
    tagged = f' Its old subcategories are now tags: {", ".join(sorted(t.name for t in tags.values()))}.' if tags else ''
    flash(f'"{name}" is now a subcategory of {parent.name}.{tagged}')
    return redirect(url_for('categories_index'))


def _refile(old_category, old_sub, new_category, new_sub):
    """Point everything filed under a category (or just one of its subcategories) somewhere else."""
    for model in (Expense, PlaidCategoryMap, ReviewRule):
        query = model.query.filter(model.category == old_category)
        if old_sub is not None:
            query = query.filter(model.sub_category == old_sub)
        query.update({'category': new_category, 'sub_category': new_sub})


def _clean_name():
    return ' '.join((request.form.get('name') or '').split())[:50]


def _category_named(name):
    return ExpenseCategory.query.filter(func.lower(ExpenseCategory.name) == name.lower()).first()


def _subcategory_named(category, name):
    return ExpenseSubCategory.query.filter(
        ExpenseSubCategory.category_id == category.id, func.lower(ExpenseSubCategory.name) == name.lower()).first()
