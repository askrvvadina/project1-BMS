# Business Management System — Page Structure

## Public Pages

- Login
- Register

## Application

### Dashboard
- Dashboard

### Users
- Users List
- Create User
- Edit User

### Branches
- Branches List
- Create Branch
- Edit Branch
- Branch Details

### Employees
- Employees List
- Create Employee
- Edit Employee
- Employee Profile

### Shifts (deferred)

The staff sidebar omits Shifts. The existing `/shifts` route displays the deferred status to Admins and Managers.

### Products
- Products List
- Create Product
- Edit Product
- Product Details

### Categories
- Categories List
- Create Category
- Edit Category

### Inventory
- Inventory Overview
- Stock In
- Stock Write-Off
- Inventory Transaction History

### Sales
- New Sale
- Sales History
- Sale Details

### Customers
- Customers List
- Create Customer
- Edit Customer
- Customer Details
- Customer Purchase History

### Finance
- Income and Expenses
- Add Income
- Add Expense
- Expense Categories

### Analytics
- Dashboard and Analytics
- Branch Comparison

### Notifications
- Notification Center

### Audit
- Audit Log

### Account
- My Profile
- Change Password



## Navigation Flow

### Authentication

Login
→ Dashboard

Register
→ Login
→ Dashboard

### Main Navigation

Dashboard
├── Users
│   ├── Users List
│   ├── Create User
│   └── Edit User
│
├── Branches
│   ├── Branches List
│   ├── Create Branch
│   └── Branch Details
│       └── Edit Branch
│
├── Employees
│   ├── Employees List
│   ├── Create Employee
│   └── Employee Profile
│       └── Edit Employee
│
├── Products
│   ├── Products List
│   ├── Create Product
│   └── Product Details
│       └── Edit Product
│
├── Categories
│   ├── Categories List
│   ├── Create Category
│   └── Edit Category
│
├── Inventory
│   ├── Inventory Overview
│   ├── Stock In
│   ├── Stock Write-Off
│   └── Inventory Transaction History
│
├── Sales
│   ├── New Sale
│   └── Sales History
│       └── Sale Details
│
├── Customers
│   ├── Customers List
│   ├── Create Customer
│   └── Customer Details
│       ├── Edit Customer
│       └── Customer Purchase History
│
├── Finance
│   ├── Income and Expenses
│   ├── Add Income
│   ├── Add Expense
│   └── Expense Categories
│
├── Analytics
│   ├── Dashboard and Analytics
│   └── Branch Comparison
│
├── Notifications
│   └── Notification Center
│
├── Audit
│   └── Audit Log
│
└── Account
    ├── My Profile
    └── Change Password

## Navigation by Role

### Admin

Dashboard
Users
Branches
Employees
Products
Categories
Inventory
Sales
Customers
Finance
Analytics
Notifications
Audit Log
Profile

### Manager

Dashboard
Employees
Products
Categories
Inventory
Sales
Customers
Analytics
Profile

### Employee

Sales
Products (read-only)
Profile
