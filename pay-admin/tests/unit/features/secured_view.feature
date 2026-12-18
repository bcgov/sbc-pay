Feature: SecuredView behaviour

  Scenario: Deletion is never allowed
    Given the SecuredView is loaded
    Then deletion should not be allowed

  Scenario: User with view role only cannot create or edit records
    Given the SecuredView is loaded
    And a user is logged in with role "pay_admin_view"
    When we check create and edit permissions
    Then create should not be allowed
    And edit should not be allowed

  Scenario: User with edit role can create and edit records
    Given the SecuredView is loaded
    And a user is logged in with roles "pay_admin_view" and "pay_admin_edit"
    When we check create and edit permissions
    Then create should be allowed
    And edit should be allowed

  Scenario: User with view role only sees the details icon
    Given the SecuredView is loaded
    And a user is logged in with role "pay_admin_view"
    When we check the list row actions
    Then only the details icon should be shown

  Scenario: User with edit role sees the edit icon
    Given the SecuredView is loaded
    And a user is logged in with roles "pay_admin_view" and "pay_admin_edit"
    When we check the list row actions
    Then only the edit icon should be shown

  Scenario: Details page shows the same fields as the form
    Given the SecuredView is loaded
    Then the details fields should match the form fields

  Scenario: Inaccessible view redirects to login on first attempt
    Given the SecuredView is loaded
    When the inaccessible view is requested
    Then the response should be a redirect to login

  Scenario: Inaccessible view returns not authorised on repeated attempt
    Given the SecuredView is loaded
    And the view has already redirected once
    When the inaccessible view is requested
    Then the response should be "not authorized"
