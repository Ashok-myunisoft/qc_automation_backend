// Shared UI login for every generated Cypress spec. This module is loaded once
// by cypress/support/e2e.js, so cy.session() receives the same setup and
// validation functions across all Cucumber bundles.
const creds = Cypress.env('TestConnections').UILogin;

function uiLogin() {
  // The trailing slash avoids an application redirect that can interfere with
  // Cypress origin tracking on this application.
  cy.visit(Cypress.config('baseUrl') + '/', {
    timeout: 120000,
    failOnStatusCode: false,
  });
  cy.get('body').then($body => {
    if ($body.find('[data-cy="Database-Input"]').length === 0) {
      cy.get('.login-btn', { timeout: 60000 }).click();
    }
  });
  cy.get('[data-cy="Database-Input"]', { timeout: 30000 })
    .should('be.visible')
    .clear()
    .type(creds.dbName);
  cy.get('.btn-submit').click();
  cy.get('[data-cy="Username-Input"]', { timeout: 90000 })
    .should('be.visible')
    .clear()
    .type(creds.userName);
  cy.get('[data-cy="Password-Input"]')
    .clear()
    .type(creds.password, { log: false });
  cy.get('.signin-button').click();
  cy.get('[data-cy="ModuleList"]', { timeout: 90000 }).should('exist');
}

Cypress.Commands.add('loginSession', () => {
  cy.session(['erp-login', creds.dbName, creds.userName], () => {
    uiLogin();
  }, {
    validate() {
      cy.visit(Cypress.config('baseUrl') + '/welcome');
      cy.get('[data-cy="ModuleList"]', { timeout: 60000 }).should('exist');
    },
    cacheAcrossSpecs: true,
  });

  // cy.session restores browser state but does not guarantee the test is left
  // on an authenticated application page.
  cy.visit(Cypress.config('baseUrl') + '/welcome');
  cy.get('[data-cy="ModuleList"] > .mat-icon', { timeout: 60000 }).should('exist');
});
